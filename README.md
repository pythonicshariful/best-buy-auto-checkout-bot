# Auto-Checkout Bot — Best Buy & P.C. Richard & Son

This bot buys a product for you, automatically, from **Best Buy**
or **P.C. Richard & Son** (pcrichard.com).

Your website (or you, from the dashboard) gives it a product link
— or a Best Buy SKU number, or a P.C. Richard model number. The
bot opens the store in Chrome, adds the item to the cart, goes
through checkout, and places the order — for **store pickup** or
**home delivery**. Best Buy is the default store; add
`"site": "pcrichard"` to a request (or pick P.C. Richard in the
dashboard) for the other store.

It can check out in two ways:

- **Guest checkout** — no store account needed. You provide the
  buyer's name, address, and card details with each request.
- **Account checkout** — the bot signs in to an account saved in
  the dashboard and pays with the **card already saved on that
  account** (you enter the card's CVV code in the dashboard).

It does **not** watch stock. A checkout starts when you ask for one.

---

## What you need

1. A Windows PC or Windows server (macOS/Linux also works, see the
   end of this file).
2. **Google Chrome** installed.
3. **Python 3.11 or newer** — see Step 1 below. (Python 3.12 is
   recommended.)
4. An internet connection.

That is all. You do not need to know programming.

---

## Step 1 — Install Python

1. Go to <https://www.python.org/downloads/> and download the
   latest Python for Windows (3.11 or newer; 3.12 recommended).
2. Run the installer.
3. **Important:** on the first installer screen, tick the box
   **"Add python.exe to PATH"** at the bottom, then click
   **Install Now**.
4. When it finishes, close the installer.

To check it worked: press the Windows key, type `cmd`, open
**Command Prompt**, type `python --version`, and press Enter.
You should see something like `Python 3.12.x`.

---

## Step 2 — Get the bot files

Put this folder somewhere simple, for example `C:\best-buy-bot`.
Avoid folders with strange characters in the name.

---

## Step 3 — Start the bot (first time)

Double-click **`run.bat`** in the bot folder.

The first time, it does everything by itself:

- creates its own private Python environment (`.venv` folder),
- installs the packages it needs,
- installs the browser engine,
- creates a settings file (`.env`) with a secret key.

This can take **a few minutes**. Do not close the window.
You only wait like this once; later starts are fast.

When it is ready, your browser opens the **dashboard** at:

```
http://127.0.0.1:8765/
```

Keep the black `run.bat` window open while the bot runs.
To stop the bot, click that window and press **Ctrl+C**, or just
close it.

> **Keep the `.env` file private and backed up.** It contains the
> secret key that protects saved account passwords and sessions.
> If you lose it, saved accounts cannot be read anymore and must
> be entered again. Never share `.env` with anyone.

---

## Step 4 — Run a safe test first

Before any real order, run the built-in test. It walks through a
full guest checkout but **stops before paying — no order is
placed and no money moves**.

Easiest way: double-click **`TEST.bat`**. It starts the bot if
needed and runs the test automatically.

- **PASS** = the bot reached checkout correctly.
- **BLOCKED** = something stopped it. Take a screenshot of the
  whole window and send it for support.

You can also test from the dashboard: at the top there is a
**Run guest dry-run test** button. Choose the **store** (Best Buy
or P.C. Richard & Son), type a product link, SKU or model number,
choose **Pickup** or **Delivery**, and click the button. A Chrome
window will open and you can watch the bot work. Please do not
click inside that Chrome window while it is working.

There is also a **Run guest LIVE test (test card)** button. It
uses a fake test card and really clicks "Place order", so the
payment is declined by Best Buy on purpose. It proves the whole
flow works end to end without spending money. It asks you to
click twice to confirm. The **Cookie clear** checkbox makes the
test start with a completely fresh browser profile, like a
first-time visitor.

---

## Using the dashboard

Open `http://127.0.0.1:8765/` in your browser while `run.bat`
is running.

- **Guest test** (top): run a dry-run or live test checkout.
  Pick the store first — Best Buy or P.C. Richard & Son.
- **Accounts**: add a store account (choose the store, then email
  + password + the CVV of its saved card). Use **Test login** to
  check the bot can sign in. Account passwords are stored
  encrypted. An account belongs to one store; add it again under
  the other store if you use both.
- **Products / Tasks**: every checkout request becomes a task.
  Click a task to see its live log — each step the bot took, and
  exactly where it stopped if something went wrong.
- **Orders**: confirmed orders with their order numbers.

The checkout Chrome window **stays open** after a task finishes,
so you can look at the final page. You can close it yourself.

### Safety guards (always on)

- **Dry-run is the default.** Nothing is paid unless a request
  explicitly says `dry_run: false`.
- **Price limit:** live checkouts require a `max_price`. If the
  cart total is above it — or cannot be read — the bot refuses
  to pay.
- **Quantity check:** if the cart quantity is not exactly what
  was requested, the bot stops.
- **SKU check:** if the cart contains a different product, the
  bot stops.

---

## Multiple profiles — how they work

The bot keeps separate Chrome profiles so buyers never mix:

- **Guest checkouts** use a pool of reusable guest profiles
  (4 by default). Each running guest checkout gets its own
  profile and its own Chrome window, so up to 4 guest checkouts
  can run at the same time. A 5th one waits for a free profile.
  Guest profiles never sign in to an account. Change the pool
  size with `BOT_GUEST_PROFILES` in `.env` (for example `8`).
  More profiles need more RAM — each Chrome window is heavy.
- **Account checkouts** get **one Chrome profile per account**,
  created automatically the first time that account is used.
  Its cookies are kept between runs, so the account usually
  stays signed in. The same account never runs two checkouts at
  the same time — the second one waits.
- Overall parallelism is limited by `BOT_CONCURRENCY` in `.env`
  (default 20 tasks). In practice, RAM is the real limit: start
  low (for example 4–8) on a small server and raise it only if
  the machine stays responsive.

---

## Connecting your website (API)

Your site starts a checkout with one HTTP request:

```
POST http://127.0.0.1:8765/api/checkout
Content-Type: application/json
```

Guest checkout example (dry-run — safe, no payment):

```json
{
  "sku": "1498843",
  "quantity": 1,
  "fulfillment": "pickup",
  "pickup_zip": "14201",
  "checkout_mode": "guest",
  "dry_run": true,
  "guest": {
    "email": "buyer@example.com",
    "phone": "2125550100",
    "first_name": "Test",
    "last_name": "Buyer",
    "address_line1": "123 Main Street",
    "city": "Buffalo",
    "state": "NY",
    "zip": "14201",
    "card_number": "4242424242424242",
    "card_expiry": "12/28",
    "card_cvv": "123"
  }
}
```

Notes:

- Use `"product_url"` instead of `"sku"` if you have the full
  product link. Either one works.
- `"site"` chooses the store: `"bestbuy"` (default — old requests
  without it keep working) or `"pcrichard"`. The link must match
  the store.
- `"fulfillment"` is `"pickup"` or `"delivery"`. For delivery,
  the guest address above is the shipping address, and you may
  add `"shipping_speed": "standard"` or `"express"`.
- For a **real order**, set `"dry_run": false` **and** add
  `"max_price": 30` (your price limit in dollars). Both are
  required — this is deliberate, so a mistake cannot spend money.
- Guest card details are stored only encrypted, are never
  written to logs, and are never returned by the API.
- Account checkout: use `"checkout_mode": "account"` and
  `"account_id": <id from the dashboard>` instead of `"guest"`.
  The account's saved card is used; its CVV comes from the
  dashboard.

The response contains a task id. Check progress any time:

```
GET http://127.0.0.1:8765/api/tasks/<task_id>
```

The task shows its state (`CREATED`, `RUNNING`, `ORDERED`,
`NEEDS_MANUAL`, `FAILED`, …), its full step-by-step log, and the
order number when an order is confirmed.

> If the bot runs on a server and your website is elsewhere, do
> not expose port 8765 to the open internet without protection.
> Put it behind your own login/VPN/reverse proxy, and set
> `BOT_API_TOKEN` in `.env` so API calls need that token.

### P.C. Richard & Son example

Same request, with `"site": "pcrichard"`. For P.C. Richard,
`"sku"` is the product **model number** (letters and digits, for
example `HADSKABAH`), or send the full pcrichard.com link as
`"product_url"`:

```json
{
  "site": "pcrichard",
  "sku": "HADSKABAH",
  "quantity": 1,
  "fulfillment": "pickup",
  "pickup_zip": "10001",
  "checkout_mode": "guest",
  "dry_run": true,
  "guest": {
    "email": "buyer@example.com",
    "phone": "2125550100",
    "first_name": "Test",
    "last_name": "Buyer",
    "address_line1": "123 Main Street",
    "city": "New York",
    "state": "NY",
    "zip": "10001",
    "card_number": "4242424242424242",
    "card_expiry": "12/28",
    "card_cvv": "123"
  }
}
```

P.C. Richard notes:

- **Pickup:** send `"fulfillment": "pickup"` and `"pickup_zip"`.
  The bot sets that ZIP in the cart, chooses In-Store Pickup, and
  uses the store the site picks first — or send `"pickup_store"`
  with a store name to choose a specific store.
- **Delivery:** send `"fulfillment": "delivery"`; the guest
  address is the shipping address. `"shipping_speed": "standard"`
  picks the cheapest/free delivery method; `"express"` picks the
  fastest one shown.
- The delivery **phone number must be a real, valid number** —
  P.C. Richard rejects 555 and toll-free numbers.
- If P.C. Richard **cannot verify the delivery address**, the bot
  stops and asks for a human instead of changing the address. It
  also stops (tab left open) if the site shows a block page.
- PayPal is not supported for P.C. Richard checkout; use a card.
- Account checkout uses the saved card + dashboard CVV. If no
  saved card is found at payment, the bot can use card details
  sent in the `"guest"` block of the same request as a fallback.

---

## Settings (`.env` file)

`run.bat` creates `.env` for you. You normally do not need to
edit it. The useful settings:

| Setting | Meaning | Default |
|---|---|---|
| `BOT_PORT` | Dashboard/API port | `8765` |
| `BOT_HOST` | Address to listen on | `127.0.0.1` |
| `BOT_DRY_RUN` | `1` = never pay unless a request says otherwise | `1` |
| `BOT_HEADLESS` | `0` = show Chrome windows (recommended). `1` = hide them (only for servers with no screen) | `0` |
| `BOT_KEEP_TAB_OPEN` | `1` = leave checkout page open after a task | `1` |
| `BOT_CONCURRENCY` | Max tasks at once | `20` |
| `BOT_GUEST_PROFILES` | Guest Chrome profiles in the pool | `4` |
| `BOT_MASTER_KEY` | Secret key — do not share or change | auto |
| `BOT_API_TOKEN` | Optional token required for API calls | empty |

After editing `.env`, restart the bot (close the `run.bat`
window and double-click it again).

---

## Updating the bot

1. Stop the bot (close the `run.bat` window).
2. Replace the bot files with the new version. **Keep your
   `.env` file and the `data` folder** — they hold your settings,
   accounts, and profiles.
3. Double-click `run.bat` again. If new packages are needed, it
   installs them automatically. (If it does not, delete the
   `.venv` folder and start again — first-run setup will repeat.)

---

## Common problems

- **"Python was not found"** — Python is not installed, or the
  "Add python.exe to PATH" box was not ticked. Reinstall Python
  (Step 1) and tick that box.
- **"Port 8765 is already in use"** — the bot is probably
  already running in another window. Close the other window, or
  change `BOT_PORT` in `.env`.
- **Dashboard does not open** — make sure the `run.bat` window is
  still open and shows no error, then open
  `http://127.0.0.1:8765/` yourself.
- **Chrome window opens but Best Buy looks stuck** — do not
  click inside it; give it a minute. The task log in the
  dashboard says what the bot is doing. If a task ends as
  `NEEDS_MANUAL`, the log line explains why (for example a
  captcha, a sign-in code, or a store with no pickup stock).
- **"Please select a pickup location" / no stores** — that
  product may not be available for pickup near that ZIP code.
  Try another ZIP or delivery.
- **Login asks for a code** — Best Buy sometimes emails/texts a
  sign-in code. The dashboard account can be set up with an app
  password for the mailbox so the bot can read the code itself;
  otherwise complete the sign-in once by hand in the profile
  Chrome window and the bot will reuse the session.
- **Something else** — screenshot the `run.bat` window and the
  task log from the dashboard, and send both for support. Never
  send your `.env` file, passwords, or card details.

---

## macOS / Linux

1. Install Python 3.11+ and Google Chrome.
2. In a terminal, inside the bot folder:

   ```bash
   python3 -m venv .venv
   .venv/bin/pip install -r requirements.txt
   .venv/bin/playwright install chromium
   ```

3. Create `.env` with at least a master key:

   ```bash
   .venv/bin/python -c "from app.crypto import generate_key; print(generate_key())"
   ```

   Put the printed key in `.env` as `BOT_MASTER_KEY=<key>`, plus
   any settings from the table above.
4. Start it:

   ```bash
   set -a; source .env; set +a
   .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8765
   ```

   On a headless Linux server (no screen), also set
   `BOT_HEADLESS=1` in `.env`. Note: Best Buy is stricter with
   headless browsers and datacenter IPs — a normal Windows
   machine with visible Chrome works best.

---

## Honest status

P.C. Richard: the checkout flow and page wording were captured
live on pcrichard.com (2027-01-02, no order placed), and the bot
walks that exact flow in tests. A **live bot run on
pcrichard.com has not been done yet** — run the dashboard guest
dry-run test first. Account saved-card payment and the final
Place Order button still need their first live confirmation;
if either is not found, the bot stops with the tab open instead
of guessing.

Best Buy, verified live on a real Windows PC (2026-12-27): guest pickup
checkout end to end — product page, store selection, cart,
contact info, billing, card entry, and clicking Place order —
including with completely cleared cookies. A test card is
declined at the final step by design, so a **real-card order
confirmation has not been proven yet**. Account sign-in is
proven; account saved-card payment and delivery checkout still
need their first live confirmation. Best Buy can also block
automated browsers or server IPs at any time — no bot can
promise 100% success on every order.
