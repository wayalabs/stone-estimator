# Stone Estimator: production plan

Updated Dec 1, 2026 (ET). **Stack: Python 3.12+ with FastAPI, on `main`.** A Next.js app was considered and dropped on Nov 17, 2026. The shop UI is server-rendered (Jinja, one CSS file, one estimate script) and is live at https://stone-estimator.vercel.app. High-level plan for a standalone estimating and quoting product. For the build instructions coding agents follow, see [HANDOFF.md](../HANDOFF.md).

Contents: [Product](#product) · [1. MVP scope](#1-mvp-scope) · [Sales tax](#sales-tax) · [Branding kit](#branding-kit-placeholder) · [2. Stack and architecture](#2-stack-and-architecture) · [3. Data model](#3-data-model) · [4. Deployment](#4-deployment) · [5. Roadmap](#5-roadmap) · [6. Monetization](#6-monetization) · [7. Risks](#7-risks) · [8. Open questions](#8-open-questions) · [Cursor Collaboration Setup](#cursor-collaboration-setup)

## Product

### What it is

Two products on one shared estimating engine, not two codebases (Edward, Nov 18, 2026). The shared core is tenants, price books, deposit terms, tax treatment, PDF render, approval, and API keys.

- **Stone estimator:** the first product, and the one this plan ships first. Estimating and quoting for stone and countertop contractors. Urban Stone Collective is the first customer and the training ground, not the whole product. Next feature after the current prototype is material sourcing: merged supplier price books feeding good, better, and best ballpark budget options for preliminary estimates (before a drawing). A final estimate uses a measured takeoff and the price book. Drawings and layout input are deferred until after that.
- **General contractor estimator:** phase 2, after the stone launch. Same engine, plus trade modules (tile, demo, framing, plumbing, electrical) and job phases. Stone-only logic stays in its own module (`src/stone_estimator/stone/`) so this can be added without a rewrite.

It is not a tool customized to one shop.

Urban Stone Collective is the first customer and the training ground, not the whole product:

- **Real jobs:** Urban Stone's quotes run through the app during dogfood.
- **Calibration data:** past and new quotes become the test set the pricing engine must reproduce to the cent.
- **Quote-format reference:** its current quote is a reference for the default layout. Each tenant applies its own branding at PDF output.

### What that means for the design

- **Multi-tenant from day one.** Every record belongs to a tenant. Adding a second contractor is configuration, not code.
- **Per-tenant price books, terms and branding.** Materials, price bands, add-ons, labor rates, deposit templates, card fee, tax jurisdiction and branding are tenant configuration.
- **Branding only at PDF output.** A tenant's `BrandProfile` is passed to the renderer. The codebase carries no customer branding.
- **Client-specific rules are overrides, not core.** A rule one customer uses (for example a promotion or a one-off material choice) is stored as that tenant's or that job's override.

### Target users

| Segment | Who |
|---|---|
| Primary | Stone and countertop fabricators and installers (small shops) |
| Secondary | Small-to-mid GCs and remodelers who price countertop scope |
| Later | Kitchen and bath showrooms, cabinet dealers |

Starting in Ohio, Kentucky and Indiana.

### Pricing model direction (suggestion)

Builds on the $49-99 per seat per month range. A suggestion, not a decision; no new market figures.

| Tier | Suggested price | Billing unit |
|---|---|---|
| Solo | $49 / month | Per company, 1 seat included |
| Shop | $99 / month | Per company, a few seats included (to decide), extra seats billed per seat |

Founding-customer offer (suggestion): early contractors lock their launch price for 12 months with a beta discount, in exchange for feedback and permission to use anonymized quotes for calibration. AI usage is capped per tenant.

### What ships at the 2026 launch vs later

| Area | At launch | Later (2027) |
|---|---|---|
| Tenancy | Multi-tenant, owner and estimator roles | Finer permissions, SSO |
| Input | Form intake in inches (length × depth per piece, backsplash height), sq ft round-up per piece, book sell rate filled in. Paste-intake is still a stub | Drawing takeoff assist, layout input, photo measurements (deferred) |
| Pricing | Deterministic pricing from tenant price books, add-ons, deposit templates, card fee, tax treatment and rates from data, review flags, human approval; first slice of supplier sourcing (good/better/best budget options) | Slab layout and yield, more supplier feeds, generic per-tenant promotions |
| Output | Branded one-page quote PDF, quote numbering, frozen pricing snapshot | E-signature, customer portal |
| Delivery | Download or share link; the user sends it | Email from the app, follow-ups |
| Billing | Stripe subscriptions for founding customers | Self-serve plans, annual billing |

## 1. MVP scope

### Materials at launch

Stone countertops only: **quartz, granite, quartzite, marble, and Chevron.** Chevron's category and price band are not defined yet (open question).

**Materials:** natural stone and quartz only. Corian and solid surface are not estimated.

### Flow

intake -> pricing -> review -> branded PDF

1. **Intake:** customer, project, material and thickness, pieces in inches (exact areas summed, then the total rounded half up to a whole sq ft), specs (edges, cutouts, backsplash, removal), slab count. Free text can be parsed into a draft that the user confirms.
2. **Pricing:** deterministic code on confirmed inputs and the tenant's price book. Integer cents.
3. **Review:** rule-based flags (price outside the material's band, missing items, implausible slab count). A person approves every quote.
4. **Render:** one-page quote PDF with the tenant's `BrandProfile`, quote number and a frozen pricing snapshot.

### Business rules

- **Deposit:** these terms apply to every quote, first match wins: **lump sum on completion for jobs of 10 sq ft or less**; **60/40 for a new contractor**; **60/40 for a larger job** (rounded sq ft strictly greater than `large_job_min_sq_ft`; the first tenant is 70, so 71 and above); **50/50 otherwise**, including a repeat customer at 70 sq ft. A repeat customer over the cutoff is 60/40 because the larger-job rule comes before the 50/50 default. New vs repeat is `QuoteRequest.customer_relationship`; `customer_type` is the contractor flag (and is also used for tax). A tenant that still leaves both large-job fields null is flagged `needs_review: large-job cutoff unset` when that cutoff could change the split.
- **Payment:** cash or Zelle is the preferred method and is quoted at the base price. There is no cash discount. A card fee applies only when the customer pays through a Stripe payment link with a card. The fee rate is a tenant setting. Visa caps credit-card surcharges at 3% and debit cards can't be surcharged; the engine flags any rate above 3%. First tenant: 3%, set Nov 18, 2026.
- **Sales tax:** see [Sales tax](#sales-tax). Rates come from data; nothing is hardcoded.
- **Sealing:** natural stone only, never quartz.
- **Scope of the service:** design, raw materials, fabrication and installation are sold as one installed service.

### Pricing data

Pricing is sourced from Stone Bot's price lists. The first tenant's price book was imported on Nov 17, 2026 into tenant data (`data/tenants/t001/pricebook.yaml`), not product defaults, and still needs Edward's confirmation. Sources:

- `/workspace/urbanstone/pricing/urban-stone-contractor-price-list.pdf`
- `/workspace/urbanstone/pricing/final/` (contains `Urban-Stone-Contractor-Price-List-2026.pdf`)
- `/workspace/urbanstone/quotes/template/README.md` (standing pricing rules: cutouts, sealing, payment terms)
- `/workspace/urbanstone/quotes/quote-log.md` (add-on prices on past quotes; past quotes are the regression set)

Imported: price bands for granite, quartz and quartzite (3cm), sink and add-on prices, cost-plus settings, deposit thresholds, card fee (3%). Gaps: marble band, Chevron category and price, tear-out, edge upgrades and backsplash prices, large-job threshold.

Supplier cost catalogs (what the shop pays) are a separate feed from the contractor price book. They live only under `STONE_ESTIMATOR_DATA_DIR`, never in the repo, and are the source for good/better/best ballpark budget options. Production loads them from Postgres (`supplier_catalogs`, one row per catalog, forced row-level security) when that tenant has imported rows, and from the data directory otherwise. Import with `python -m stone_estimator.stone.import_db_catalogs` (see [Catalog import runbook](#catalog-import-runbook)). The command and the customer pages never print supplier costs or margins. Every catalog row keeps the supplier's printed name, code, price, unit, slab size, list, and page; inferred units are marked. The same stone from two suppliers is kept as two entries. A verification script re-extracts each source PDF and reports match rates by name, not costs.

The shop form shows the price book's customer sell band (low end prefilled) and each add-on's customer price. Those are quote rates, not supplier costs. On Nov 19, 2026 the live form was loading add-on names and not the band, so no dollar rate appeared until an installed price was typed by hand. That is fixed on this branch. The `example` book is test data. `t001` is the first tenant's book and is in the price-book menu.

### Client-specific overrides (not core)

These belong to the Urban Stone tenant or to a single job, using the same override pattern:

- **Unsupported materials:** Corian and solid surface are rejected on new estimates. Historical stored quotes stay readable.
- **Free sink promotion:** Urban Stone's free stainless sink for kitchens of at least 50 sq ft, 18-gauge only. Stored as that tenant's override; nothing sink-specific is in the core pricing.
- **Branding note:** each tenant's quote branding lives only in its own branding config, outside the codebase, and is applied when the PDF is rendered.

### Out of scope at launch

Drawing takeoff and layout input (deferred), slab layout, sending email, collecting payment in-app, and the general contractor product (phase 2: tile, demo, framing, plumbing, electrical, and job phases).

## Sales tax

Ohio rules as researched on Nov 17, 2026. Quotes are not held for a tax reviewer.

| Sale | Treatment | Quote shows |
|---|---|---|
| Design + raw materials + fabrication + installation sold as one installed service (residential or contractor-managed) | Construction contract (ORC 5739.01(B)(5), OAC 5703-9-14). The contractor pays tax on the materials it buys. Bundling design and fabrication doesn't change this. | No sales-tax line |
| Material-only or fabrication-only sale to a homeowner | Retail sale, taxable | Tax line at the county rate |
| Counters installed as business fixtures (e.g. commercial bars and counters) | Taxable | Tax line at the county rate |
| Material- or fabrication-only sale to a contractor or business | Needs review (exemption certificates, dual-role election) | No tax line until a person decides |
| Jobs outside Ohio | Needs review (only Ohio researched) | No tax line until a person decides |

- **Dual-role election:** a fabricator that both sells at retail and installs under construction contracts must elect how slab purchases are taxed (OAC 5703-9-14(F)).
- **Deposit cap:** ORC 4722 limits deposits on residential contracts over $25,000 to 10%, or up to 75% of special-order items. The engine raises a high-severity flag when a schedule exceeds it.
- **Right to cancel:** ORC 1345.22 gives a 3-day right to cancel for contracts signed at the customer's home. The engine adds a reminder on Ohio residential jobs.
- **Rates (Q4 2026, no change announced for Jan 1, 2027):** Ohio state 5.75%; combined Hamilton 7.80%, Butler 6.50%, Clermont 6.75%, Warren 7.25%, Montgomery 7.50%. Kentucky 6%, Indiana 7%. Stored in `data/tax/rates.yaml`.
- **Past quotes:** one past Ohio residential installed quote showed a 7.8% tax line. Under the construction-contract rule it would show none; the regression test reproduces it only with a per-job tax override, which raises a review flag.

## Branding kit (placeholder)

A product branding kit (logo, colors, typography, chevron mark placement) is planned but **not located yet**. Its slots are in `data/branding/kit-placeholder.yaml`, all empty. The kit stays fully separate from any tenant's brand.

A tenant's own quote branding lives outside the repo at `STONE_ESTIMATOR_DATA_DIR/tenants/<id>/branding.yaml`, with a `brand/` folder for the logo PNG and TTF files. `heading_font_file`, `body_font_file`, and `body_bold_font_file` name exact files in that folder. If those are empty, `heading_font` and `body_font` are matched and `*VariableFont*` files are skipped. The PDF is the approved one-page quote: a full-width `primary_color` header (wordmark, tagline, phone · email · website), title and quote number, three columns, project scope, a pricing table with a total bar, a payment box, terms, and a `primary_color` footer. `wordmark`, `wordmark_sub`, `cash_note`, and `terms` come from the profile. A terms body may use `{card_fee_pct}`, `{card_fee}`, `{card_total}`, `{deposit_pct}`, and the same kind of placeholder. The deposit schedule is always added as its own bullet. A missing or unloadable font falls back to Helvetica and Helvetica-Bold, never an oblique face. Websites are shown without the scheme or a trailing slash. Small labels on white use the accent only when it is dark enough; otherwise they use a darkened mix of the accent and `primary_color`. No shop name, color, or font is hardcoded. The example tenant's fake branding is the only branding in the repo.

![Example tenant quote](example-quote.png)

## 2. Stack and architecture

| Layer | Choice |
|---|---|
| Language | Python 3.12+ |
| Web framework | FastAPI, served by uvicorn |
| Models and validation | pydantic v2, pydantic-settings for config |
| Database | SQLAlchemy 2 + Alembic; SQLite for local/dev, Postgres in production (Neon; forced row-level security on every tenant table) |
| PDF | ReportLab 5.1.0 (pure Python, no system libraries) |
| Config data | YAML per tenant (price book, branding) and a shared tax-rate table |
| Payments | Stripe (subscriptions; payment links for customer card payments) |
| Tests and lint | pytest, httpx, ruff; CI on GitHub Actions |

Dependencies are pinned in `pyproject.toml`. The code is laid out as `src/stone_estimator/` with a `pipeline/` package holding one module per stage (see [Cursor Collaboration Setup](#cursor-collaboration-setup)).

Guardrails:

- **Deterministic pricing.** The AI model never sets a price. It may only turn free text into a draft that the user confirms.
- **PII scrub** before any text is sent to a model; contact fields never go to the model.
- **Strict structured output** from the model, validated against a schema; on failure the request fails and the user fills the form. No silent defaults.
- **Human approval** before a quote is final or rendered.
- **No internal cost data on public routes.** Anonymous requests never get the cost build-up (`internal_breakdown`), cost-plus pricing, or supplier unit costs. Those need a key for the same tenant. A test fails if the public response carries them.
- **Usage caps** on model calls per tenant.

## 3. Data model

Summary (Postgres, every table keyed by tenant, money in integer cents, rates as data):

- **Tenants and users:** tenants, memberships and roles, `BrandProfile`, quote-number prefix and sequence.
- **Price book:** material categories and price bands, suppliers and price lists, materials (slabs), add-ons (cutouts, edges, backsplash, removal, sealing), labor rates, pricing config.
- **Terms and payment:** deposit templates, small/large thresholds, card fee rate, tax jurisdictions and rates.
- **Overrides:** tenant-level and job-level overrides (promotions, material exceptions).
- **Work:** customers, quote requests, line items, quotes with a frozen pricing snapshot, approvals, audit log, model usage.

## 4. Deployment

- The FastAPI app is deployed on Vercel from `main`: https://stone-estimator.vercel.app. Do not change the Vercel project settings or env vars from an agent. A container image is still optional.
- Production database is Neon (project "Stone estimator", database `stone_estimator`, branch `production`). Checked read-only on Dec 1, 2026: migrated to `d4a91c0e6b18`, forced row-level security on the five tenant tables, tables owned by `stone_estimator_owner`, app role `stone_estimator_app` is not a superuser and has no `BYPASSRLS`, 9 `t001` supplier catalogs imported (8 active), one active key. Not checked: the Vercel env vars. The default SQLite file does not persist on Vercel, so quote save and API keys do nothing useful until `STONE_ESTIMATOR_DATABASE_URL` there is the app-role Neon URL.
- Neon plan and backups: Free plan, 6-hour history retention, `production` branch not protected. This is shorter than the daily backups below. A snapshot schedule or a paid plan is Edward's decision.
- The two Neon owner roles have `BYPASSRLS` (Neon's default). Use the owner URL only for Alembic, never on Vercel.
- Price books in `data/tenants/` (the `example` demo book and `t001`) are in the repo and are what the live form reads today. Supplier YAML is not in the repo and must not be added to the Vercel bundle.
- Managed Postgres with daily backups (Neon). Private storage for PDFs is still open.
- The unauthenticated estimate (`POST /v1/estimate/check` without `X-API-Key`, and the `/estimate` form) is customer-facing: rate pricing and totals only, no `internal_breakdown`, and cost-plus inputs return 403. A valid key for the same tenant unlocks cost-plus and the internal build-up. Anonymous requests are limited per client address by `STONE_ESTIMATOR_PUBLIC_ESTIMATE_RATE_LIMIT` (default 30 per minute per process). Serverless runs many processes, so Edward should also add an edge rate-limit rule in the Vercel firewall, and set `STONE_ESTIMATOR_CLIENT_IP_HEADER=X-Forwarded-For` once confirmed that Vercel overwrites it with the client address. If that header is set and a request lacks it, the request fails with 400.
- Secrets in the host's environment settings only. `.env.example` holds names, never values.
- CI runs ruff and pytest on every pull request.

### Catalog import runbook

Edward runs this from a machine that already has the private supplier YAML. Nothing in this list is committed. Do not paste the URLs into the repo, a PR, or a chat log that gets archived with the code.

1. Neon was chosen and the database exists (Dec 1, 2026). Steps 1 to 4 are kept as the runbook for a new database or a new environment. Supabase would also work with `postgresql+psycopg`.
2. Use a direct or session connection on port 5432. Do not use a transaction-mode pooler (Supabase's 6543 pooler). The app sets `app.tenant_id` for the transaction, and a transaction pooler can drop that.
3. Two URLs:
   - Owner URL, for Alembic only (`STONE_ESTIMATOR_MIGRATION_DATABASE_URL`). This role can create the app role and policies.
   - App URL (`STONE_ESTIMATOR_DATABASE_URL`). User `stone_estimator_app` (or `STONE_ESTIMATOR_APP_DB_ROLE`), `NOSUPERUSER`, `NOBYPASSRLS`. The migration creates the role. Set its password with `ALTER ROLE` outside the repo. This is the URL Vercel should get.
4. On the machine with the private data directory:

```bash
pip install -e '.[postgres]'
export STONE_ESTIMATOR_MIGRATION_DATABASE_URL='postgresql+psycopg://OWNER:PASSWORD@HOST:5432/DB'
export STONE_ESTIMATOR_DATABASE_URL='postgresql+psycopg://stone_estimator_app:PASSWORD@HOST:5432/DB'
alembic upgrade head
python -m stone_estimator.stone.import_db_catalogs \
  --tenant t001 \
  --data-dir "$STONE_ESTIMATOR_DATA_DIR"
python -m stone_estimator.keys create --tenant t001 --name "shop laptop"
```

The import prints how many catalogs and items were written. It does not print prices. If it prints `no supplier catalogs were imported`, the YAML is not at `tenants/t001/suppliers/*.yaml` under that data directory. PDF-to-YAML is the older command `python -m stone_estimator.stone.import_catalog` and also writes only into the private directory.

5. In the Vercel project (Edward, not an agent): set `STONE_ESTIMATOR_DATABASE_URL` to the app URL. Optionally set `STONE_ESTIMATOR_DEFAULT_TENANT=t001` so the form opens on that book instead of `example`. Redeploy so the new env is picked up. Do not set the owner URL on Vercel. Do not upload supplier YAML.
6. Open `/estimate`, choose `t001`. The quartz book price should read from the database price book (about $60.00–$78.00 per sq ft at 3 cm, as of the Nov 11, 2026 list) once the tenant config import below has run. After the import, a preliminary estimate with no installed price also shows good / better / best. Those totals are customer prices. The page must not show supplier unit costs.
7. The first tenant's larger-job cutoff is set: strictly over 70 sq ft. Exactly 70 stays 50/50 for a repeat customer. 71 is 60/40. A new contractor is 60/40 either way, once the job is over 10 sq ft.

### Tenant config import runbook

Price book (cost-plus included) and branding (profile, logo, seal, fonts) are stored per tenant in `tenant_pricebooks` and `tenant_brand_files`, with forced row-level security. The private folder stays on the owner's computer. Nothing private is committed. Supplier YAML and the email and quote-template kits are not part of this import.

Order matters, because a hosted deploy reads this config from the database only:

1. Check out the PR branch (discard any local edit to `data/tenants/t001/pricebook.yaml` first; the notes live in the private copy, not the repo).
2. `alembic upgrade head` with `STONE_ESTIMATOR_MIGRATION_DATABASE_URL` set to the owner URL. Revision `e7a3b9d15c24` creates both tables, grants the app role DML, and enables and forces RLS.
3. With `STONE_ESTIMATOR_DATABASE_URL` set to the app-role URL, validate and load:

```bash
python -m stone_estimator.import_tenant_config --tenant t001 \
  --data-dir "$STONE_ESTIMATOR_DATA_DIR" --dry-run
python -m stone_estimator.import_tenant_config --tenant t001 \
  --data-dir "$STONE_ESTIMATOR_DATA_DIR"
```

   Flags: `--tenant`, `--data-dir`, `--only all|pricebook|branding`, `--dry-run`. The command validates everything first and writes in one transaction. It prints counts, file names, and the names of open items (empty bands, missing cost-plus, `confirmed_by_owner` false). It prints no prices, margins, or URLs, and it leaves `confirmed_by_owner` as the file has it.
4. Confirm `STONE_ESTIMATOR_DEFAULT_TENANT=t001` on Vercel (Edward). In hosted mode the book menu lists only that tenant, and any tenant with no rows (including `example`) returns an error instead of reading bundled files.
5. Merge and deploy. Deploying before step 3 makes `t001` estimates and PDFs fail loudly. That is intended: production never falls back to files.

Re-run step 3 whenever the price book or brand kit changes. A brand file removed from `brand/` is removed from the database. Cost-plus margins are still in this repo's git history from before this change, which is acceptable only while the repository stays private.

### Upgrade plan (to Dec 28, 2026)

| Order | What | Blocked on |
|---|---|---|
| 1 | Neon database, migrations, catalog import, one key: done (Dec 1, 2026). Vercel env check and default tenant: open | Edward, runbook above |
| 2 | Confirm the t001 price book. The larger-job cutoff is strictly over 70 sq ft | Edward confirms the book |
| 3 | Stripe payment link for the card total only. Cash/Zelle stays the base price | Database, and Edward's Stripe account |
| 4 | Keep branding.yaml, the logo, and the font files in the private data dir, then run `import_tenant_config` | Edward |
| 5 | Marble band, Chevron, backsplash, edge, and tear-out prices | Edward |
| 6 | Paste intake that the user confirms before pricing | Code |
| Later | Drawings, email, general-contractor trades | After launch |

What is already on main: book prices on `/estimate`, inch intake, half-up square footage, selectable good/better/best, and a Postgres path for supplier catalogs. The larger-job cutoff for the first tenant is strictly over 70 sq ft. Real branding files stay outside the repo.

## 5. Roadmap

| Milestone | Dates (ET) |
|---|---|
| Prototype | Wed Nov 18 - Tue Dec 1, 2026 |
| Internal dogfood on real Urban Stone jobs | Wed Dec 2 - Fri Dec 18, 2026 |
| Code freeze and hardening | Mon Dec 21 - Wed Dec 23, 2026 |
| Launch (v1.0), stone product | Mon Dec 28, 2026 |
| Beta with 5 external contractors | Jan - Feb 2027 |
| General contractor product (phase 2) | After the stone launch, 2027 |

Prototype exit (Dec 1): the pipeline runs end to end on the first tenant's imported price book, reproduces at least 5 past quotes to the cent, renders a branded one-page PDF, enforces approval, and passes CI. Details are in [HANDOFF.md](../HANDOFF.md).

Honest read: the stone MVP and the first tenant are realistic for 2026, plus 1-2 founding contractors onboarded by hand. The 5-contractor beta, drawing takeoff, the general contractor product, and self-serve signup slip to 2027. If the prototype runs late, launch moves to early January rather than cutting tests or the approval step.

## 6. Monetization

Positioning: the stone-and-countertop specialist, against generic estimating tools.

Competitor prices from Edward's Nov 2026 research:

| Tool | Price |
|---|---|
| Clear Estimates | $59-79 / user / month |
| Quotr Lite | $79.90 / month |
| Kreo Pro | $175 / month |
| Togal | $299 / month |
| STACK | $299-349 / month |
| Beam AI | $8K-25K / year (done for you) |

None of these is stone- or countertop-specific. Suggested tiers are in the [Product](#product) section.

## 7. Risks

| Risk | Mitigation |
|---|---|
| A wrong price reaches a customer | Deterministic engine, golden tests, review flags, human approval |
| Pricing not sourced in time | Import the first tenant's price book in week 1; block launch until it's confirmed |
| The model invents a measurement | Model output is a draft only; pricing runs on confirmed fields |
| Tax or card-fee errors | Rates from config only; check card-surcharge rules before enabling the fee |
| Client rules leak into the core | Overrides are tenant or job data, never code |
| Cross-tenant data leak | Tenant scoping on every query, tests for it in CI |

## 8. Open questions

1. **Chevron:** which category, and what price? Is "Chevron" also a branding mark (kit placement slot)?
2. **Large-job threshold** for 60/40 (sq ft or dollars). Small jobs are settled: 10 sq ft or less is lump sum. Until it is set, quotes that could go either way carry `needs_review: large-job cutoff unset`.
3. **Card fee rate** for other tenants (Urban Stone is 3%, credit only, Visa cap).
4. **Tax notes:** Ohio treatment is in the sales-tax section. Quotes are not held for a reviewer.
5. **Ohio county rate config:** confirm the counties to support and who updates rates each quarter.
6. **Pricing import:** confirm the imported price book; add the marble band and tear-out, edge-upgrade and backsplash prices.
7. **Branding kit:** where it is.
8. **Database host:** Neon (decided; set up Nov 20, 2026). The app host is Vercel. Open: confirm the Vercel `STONE_ESTIMATOR_DATABASE_URL` is the app-role URL, and whether to set a snapshot schedule.
9. **Product name.**
10. **Large-job cutoff** so 60/40 can be applied automatically on larger jobs. The new-vs-repeat field (`customer_relationship`) is in place.
11. **Supplier lists:** confirm the unit on each book when the page does not print one; add further suppliers as files arrive.
12. **Tenant config in production:** decided (Edward, Dec 2, 2026): Neon tables with forced row-level security, loaded with `import_tenant_config` (see the runbook above). Open: whether to move brand binaries to object storage later, and a key `rotate` command.
13. **Pooled Neon connection:** the runbook says a transaction-mode pooler can drop `app.tenant_id`. The app sets it with a transaction-local `set_config`, which should survive transaction pooling, and serverless needs pooling to avoid exhausting connections. Untested. Test it on a temporary Neon branch before changing the runbook; psycopg prepared statements are the likely risk.

## Cursor Collaboration Setup

Coding agents work from [HANDOFF.md](../HANDOFF.md) and coordinate in [STATUS.md](../STATUS.md). Edward reviews and merges.

### Starter prompt for Cursor

```text
You're building the Stone Estimator, a multi-tenant SaaS for stone countertop quotes.
Read HANDOFF.md, then docs/production-plan.md. HANDOFF.md is the source of truth for
rules, contracts and the definition of done.

Stack: Python 3.12+, FastAPI, uvicorn, pydantic v2, SQLAlchemy 2 + Alembic, ReportLab.
Deps are pinned in pyproject.toml. Code lives in src/stone_estimator/; tests in tests/ (pytest).

Hard rules:
1. Pricing is deterministic code with integer cents. The model never sets a price.
2. Branding comes only from a BrandProfile passed at render time. No customer branding in code.
3. Rates, thresholds, card fee and tax come from config, never hardcoded.
4. Client-specific rules are tenant or job overrides, not core.
5. Never push to main. Work on feat/<module>, claim it in STATUS.md first.

Start: pick an unclaimed workstream in STATUS.md, claim it, set up the venv
(pip install -e '.[dev]'), run pytest, then implement against the pydantic models in
src/stone_estimator/pipeline/models.py. Keep ruff and pytest green.
```

### File tree

Current tree (`main`, plus the shop UI and catalog import on the open branch):

```text
.
├── .github/workflows/ci.yml
├── alembic.ini, migrations/        # Alembic migrations (initial: tenants, customers, quotes)
├── data/
│   ├── branding/kit-placeholder.yaml   # empty branding-kit slots
│   ├── tax/rates.yaml                  # state and county rates
│   └── tenants/<id>/pricebook.yaml     # per-tenant price books (example = test values)
├── HANDOFF.md, README.md, STATUS.md, docs/production-plan.md
├── pyproject.toml
├── src/stone_estimator/
│   ├── main.py                 # FastAPI app: /health, /v1/estimate/check, /, /estimate
│   ├── config.py               # STONE_ESTIMATOR_* settings (data dir, database URL)
│   ├── api/estimate.py         # check endpoint (DB catalogs, else YAML)
│   ├── db/                     # SQLAlchemy models, session, tenant-scoped repository
│   ├── web/                    # shop pages, inch intake, book prices
│   └── pipeline/
│       ├── models.py           # QuoteRequest, LineItem, Quote, BrandProfile, enums
│       ├── materials.py        # reject Corian and solid surface
│       ├── terms.py            # deposit templates and installment math
│       ├── pricebook.py        # PriceBook model and loader
│       ├── pricing.py          # rate and cost-plus pricing, integer cents
│       ├── tax.py              # tax treatment and rates
│       ├── review.py           # review flags
│       ├── render.py           # quote PDF, branding at render time only
│       └── intake.py           # stub
│   └── stone/                  # stone-only product module (WS7, feat/supplier-sourcing)
└── tests/                      # pricing, golden past quotes, tax, render, db, api, guards
```

Planned additions are listed per workstream in [HANDOFF.md](../HANDOFF.md).

### Who writes what

| Bot-authored (reviewed by Edward) | Built by agents in Cursor or Edward |
|---|---|
| This plan, HANDOFF.md, STATUS.md | Intake API and parsing |
| Scaffold, models, terms and materials rules, pricing, tax, render, DB and check endpoint (prototype) | Hardening of pricing and review flags |
| Price-book import from the sources in section 1 (as tenant data) | PDF rendering |
| CI workflow | Persistence, auth, Stripe, deployment |

### Keep it lean

Plain functions per pipeline stage, with typed inputs and outputs. No agent framework, graph runtime or multi-agent orchestration inside the app. The guardrails in section 2 are small modules with tests. Add an orchestration layer only if a later feature (drawing takeoff) truly needs multi-step, resumable runs.
