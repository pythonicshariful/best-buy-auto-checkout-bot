# Best Buy Auto-Checkout Bot

Server-side auto-checkout for Best Buy. Your site sends a product
link or SKU; the bot opens Best Buy in Chrome on your server, adds
the item to cart, and completes checkout for **pickup or delivery**,
as either:

- **Account checkout** — signs in to a Best Buy account saved in
  the dashboard and pays with the **saved card on file** (CVV from
  the dashboard), or
- **Guest checkout** — no Best Buy account. Guest checkout has no
  saved card, so each request must include the full card and
  billing/shipping details. They are stored only encrypted, are
  never logged, and are never returned by the API.

No stock monitoring: a checkout starts when your site calls the API.

> **Status:** test build. The account flow (login/OTP, cart,
> checkout, saved-card CVV) is proven on a real machine; guest
> checkout entry + Contact-info step, pickup/shipping radio
> names, the store drawer, and the signed-in pickup checkout
> layout were captured live on 2026-12-24. Guest sections behind
> Contact-info Continue (pickup person, shipping/billing address,
> card fields) and the per-store select button were **not**
> captured and remain unverified. A real place-order has not yet
> been proven.
> Always test with `dry_run: true` first (it is the default).

## Install (server)

Requirements: Python 3.12, Google Chrome.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium

cp .env.example .env
# Generate the encryption key, put it in .env as BOT_MASTER_KEY:
.venv/bin/python -c "from app.crypto import generate_key; print(generate_key())"
# Also set BOT_API_TOKEN in .env to a long random value.
```

Run (bind to localhost, put your site/reverse proxy in front; never
expose the dashboard directly to the internet):

```bash
set -a; source .env; set +a
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Dashboard: `http://127.0.0.1:8765/` — add Best Buy accounts there
(email, password, IMAP for email codes, saved-card CVV), proxies,
and watch task logs. Health: `GET /health`.

## API for your site

Header `X-Api-Token: <BOT_API_TOKEN>` when a token is set.
`POST /api/checkout` creates and starts a task, returns `task_id`
+ `status_url`; poll `GET /api/checkout/{task_id}` for state,
event log, and order number when placed.

### Account checkout, delivery (dry-run)

```bash
curl -X POST http://127.0.0.1:8765/api/checkout \
  -H 'Content-Type: application/json' -H 'X-Api-Token: YOUR_TOKEN' \
  -d '{"product_url":"https://www.bestbuy.com/site/example/1234567.p",
       "quantity":1,"fulfillment":"delivery",
       "checkout_mode":"account","account_id":1,
       "dry_run":true,"max_price":499.99}'
```

Account + pickup: `"fulfillment":"pickup"` plus
`"pickup_zip":"14201"` and optionally `"pickup_store":"Name"`.
Without ZIP/store the store already selected on the page is used
(the response warns about this).

### Guest checkout, delivery (dry-run)

```bash
curl -X POST http://127.0.0.1:8765/api/checkout \
  -H 'Content-Type: application/json' -H 'X-Api-Token: YOUR_TOKEN' \
  -d '{"sku":"1234567","quantity":1,"fulfillment":"delivery",
       "checkout_mode":"guest","dry_run":true,"max_price":499.99,
       "guest":{"email":"buyer@example.com","first_name":"Buyer",
         "last_name":"Name","phone":"5551234567",
         "address_line1":"123 Main Street","city":"Buffalo",
         "state":"NY","zip":"14201","card_number":"....",
         "card_expiry":"12/30","card_cvv":"..."}}'
```

Guest + pickup: `"fulfillment":"pickup"` with `pickup_zip`
(address fields still required as card billing address).

### Rules built in

- `dry_run` defaults to **true**: walks product → cart → checkout
  → fulfillment → guest form, never types the card, never clicks
  Place order.
- Live run (`"dry_run":false`) **requires `max_price`**; unreadable
  or over-limit total stops the bot before paying.
- Any step that cannot find its button/field (guest entry, pickup
  option/store, place order) parks the task as `NEEDS_MANUAL` with
  a clear log instead of guessing. Captcha/security pages too.
- `"start":false` creates the task without running it.

## Running costs

- Your server (bot + Chrome; ~0.5–1 GB RAM per simultaneous
  checkout, keep concurrency modest).
- Residential proxies if Best Buy blocks your server IP (add in
  dashboard; optional, often needed on datacenter IPs).
- Optional captcha-solver account if enabled per profile.
- No licence/subscription fee for the bot itself.

## Not yet live-proven

- Real place-order → order confirmation (account or guest).
- Guest sections behind Contact-info Continue (pickup person,
  shipping/billing address, card number/expiry/CVV) on live
  bestbuy.com: never captured, wording-based, fixture-tested,
  fail closed as `NEEDS_MANUAL` if expected fields are absent.
  Guest entry ('Continue as Guest' link) and Contact info
  (Email address + Phone number, both required) ARE live-captured.
  Raw id/class/data-* attributes were not capturable via the
  browser view, so accessible-name (label/role) locators are used
  instead, which Playwright supports natively.
- Guest shipping can cost money (saw $5.49) where signed-in was
  free: the max-price guard always uses the live cart/checkout
  total, never an assumed-free-shipping total.
- Per-store select button in the pickup store drawer (rows never
  rendered during live capture; no match = `NEEDS_MANUAL`).
- Running on your specific server/IP.
- SKU-only product URLs (`/site/-/{sku}.p` form).

Verify in order: dry-run account delivery → dry-run guest pickup
→ one cheap live order with low `max_price`, watching the task log.
