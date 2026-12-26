# Best Buy Auto-Checkout Bot

## Easiest way to test (Windows)

**Double-click `TEST.bat`** in this folder. That is all.

- First time, it installs everything by itself (a few minutes —
  do not close any window).
- Then it starts the bot server if needed and runs the guest
  checkout dry-run test automatically.
- **PASS** on screen = the bot walked product → cart → checkout →
  guest form and stopped before Place order. No order is placed,
  no payment is taken.
- **BLOCKED** = send a screenshot of the whole TEST window.

No terminal, no PowerShell, no commands to type. You can also
open the dashboard (`http://127.0.0.1:8765/`) and click the big
**Run guest dry-run test** button at the top — same test, with a
Pickup/Delivery choice.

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
> checkout, saved-card CVV) is proven on a real machine. Captured
> live on 2026-12-24 (signed-out guest + signed-in inspection):
> guest entry ('Continue as Guest', link or button depending on
> render), Contact info, shipping-address exact labels (State is
> a native-select combobox), shipping-details speed radios
> (Standard/Express) and 'Switch to pickup', pickup details
> ('Switch to shipping', 'In-Store' radio, Edit Pickup Person
> dialog), payment 'Card number' field plus 'Expiration date'
> and 'Security code' fields revealed after typing it, the
> Billing address 'Add new' button, pickup/shipping radio
> names, and the store drawer. Still **unverified**: billing
> address input fields (behind 'Add new') and the per-store
> select button.
> A real place-order has not yet been proven.
> Always test with `dry_run: true` first (it is the default).
>
> Guest product-page stall (live 2026-12-26: homepage ok, product
> goto 20s timeout on every retry with a fresh ephemeral profile)
> is addressed by reusable guest profiles (`BOT_GUEST_PROFILES`,
> default 4, under `data/profiles/guest-*`; extra guest tasks wait
> for a free profile) plus a navigation recovery ladder (direct →
> homepage reload + direct → homepage search click-through →
> long-timeout direct), each attempt logged. Live retest pending.
>
> The bot Chrome opens **visibly by default** (headed). Set
> `BOT_HEADLESS=1` in `.env` only on a server with no display.
> Headed guest checkout launches its guest profile as a plain
> Chrome process and attaches over CDP (ports 9331+), like the
> account profiles — bot-launched Chrome stalls on product
> pages even headed (live 2026-12-26). Account login goes
> homepage → Account → Sign In with human clicks, recovery-phone
> skip and a "Hi," confirmation, ported from the earlier Best
> Buy bot where it was proven live; direct sign-in URL errors.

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

## Guest dry-run test (Windows)

Proves the guest flow on your own PC without placing an order,
using test details and `dry_run: true`.

**Easy way (no terminal):** double-click **`TEST.bat`** in the
bot folder. It sets up (first time only), starts the server if
needed, runs the pickup guest dry-run, and shows PASS/BLOCKED.
Or open the dashboard (`http://127.0.0.1:8765/`) and click
**Run guest dry-run test** at the top — there you can also pick
Delivery and change the product link/SKU.

**Manual way (terminal):**

1. Clone the repo and enter the folder:

   ```bat
   git clone https://github.com/pythonicshariful/best-buy-auto-checkout-bot.git
   cd best-buy-auto-checkout-bot
   ```

2. Start the bot: double-click `run.bat` (first run installs
   everything) and keep that window open until the dashboard
   loads at `http://127.0.0.1:8765/`.
3. Open a **second terminal** in the same folder and run:

   ```bat
   .venv\Scripts\python.exe scripts\guest_dryrun.py
   ```

   Options: `--fulfillment delivery` (default `pickup`),
   `--sku 1498843`, `--port 8765`. If `BOT_API_TOKEN` is set in
   `.env`, also set it in this terminal
   (`set BOT_API_TOKEN=...`) or pass `--token ...`.

Success looks like: a Chrome window walks product → cart →
checkout → Continue as Guest → guest form, stops **before**
Place order (card never typed), and the script ends with
`PASS: guest dry-run walked checkout...` and `orders=0`.

If it ends with `BLOCKED`, send a screenshot of the full second
terminal output plus the dashboard task log for that task. Do not
send `.env` or any token. "Could not connect" means `run.bat`
is not running yet — start it first, then re-run the script.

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

### Account checkout, pickup (dry-run)

```bash
curl -X POST http://127.0.0.1:8765/api/checkout \
  -H 'Content-Type: application/json' -H 'X-Api-Token: YOUR_TOKEN' \
  -d '{"sku":"1234567","quantity":1,"fulfillment":"pickup",
       "pickup_zip":"14201","pickup_store":"Store Name",
       "checkout_mode":"account","account_id":1,
       "dry_run":true,"max_price":499.99}'
```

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

### Guest checkout, pickup (dry-run)

Same guest payload as above with `"fulfillment":"pickup"` and
`"pickup_zip":"14201"` (address fields still required as card
billing address). The pickup person defaults to the guest
contact details; add `pickup_first_name`/`pickup_last_name`/
`pickup_email`/`pickup_phone` inside `guest` when someone else
picks up.

Delivery speed: `"shipping_speed":"standard"` (default) or
`"express"` — selects the matching radio on the Shipping
details section; a requested express option that is not offered
parks the task as `NEEDS_MANUAL` instead of silently shipping
standard.

### Rules built in

- `dry_run` defaults to **true**: walks product → cart → checkout
  → fulfillment → guest form, never types the card, never clicks
  Place order.
- Live run (`"dry_run":false`) **requires `max_price`**; unreadable
  or over-limit total stops the bot before paying.
- Any step that cannot find its button/field (guest entry, pickup
  option/store, place order) parks the task as `NEEDS_MANUAL` with
  a clear log instead of guessing. Captcha/security pages too.
  Checkout renders two `Place order` buttons (main + summary);
  the bot clicks the first visible one.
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
- Billing address input fields on live bestbuy.com: they render
  only after clicking 'Add new' and were never captured;
  wording-based, fixture-tested, and a live guest run parks as
  `NEEDS_MANUAL` if they do not fill. There is no name-on-card
  field and no same-as-shipping checkbox.
  Live-captured 2026-12-24: guest entry ('Continue as Guest',
  link or button), Contact info (Email address + Phone number,
  both required), shipping-address labels, shipping speed
  radios, 'Switch to pickup'/'Switch to shipping', pickup
  person + Edit Pickup Person dialog, 'Card number' plus the
  'Expiration date'/'Security code' fields revealed after
  typing it, and the Billing address 'Add new' button. Raw id/class/data-* attributes were not capturable via
  the browser view, so accessible-name (label/role) locators are
  used instead, which Playwright supports natively.
- Guest shipping can cost money (saw $5.49) where signed-in was
  free: the max-price guard always uses the live cart/checkout
  total, never an assumed-free-shipping total.
- Per-store select button in the pickup store drawer (rows never
  rendered during live capture; no match = `NEEDS_MANUAL`).
- Running on your specific server/IP.
- SKU-only product URLs (`/site/-/{sku}.p` form).

Verify in order: dry-run account delivery → dry-run guest pickup
→ one cheap live order with low `max_price`, watching the task log.
