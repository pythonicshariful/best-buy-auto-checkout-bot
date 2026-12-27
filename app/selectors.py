"""Page detection and element selectors.

Text/role-based selectors first (they survive class-name changes),
CSS fallbacks after. Live Best Buy selectors must be re-verified against
the real pages during the client-Mac test; when a step cannot find its
element the worker parks the task as NEEDS_MANUAL instead of guessing.
"""
from __future__ import annotations

import re
from enum import Enum


class PageKind(str, Enum):
    PRODUCT = "PRODUCT"
    QUEUE = "QUEUE"
    SIGNIN = "SIGNIN"
    CART = "CART"
    CHECKOUT = "CHECKOUT"
    TWO_FA = "2FA"
    PAYPAL = "PAYPAL"
    CONFIRMATION = "CONFIRMATION"
    ADDRESS_VERIFY = "ADDRESS_VERIFY"  # suggested vs as-entered dialog
    MANUAL = "MANUAL"      # captcha / security check / blocked
    UNKNOWN = "UNKNOWN"


QUEUE_PATTERNS = [
    r"you'?re in line", r"waiting room", r"please wait",
    r"your turn", r"queue", r"high demand",
]
MANUAL_PATTERNS = [
    r"verify you are human", r"captcha", r"security check",
    r"unusual activity", r"access denied", r"are you a robot",
]
CONFIRMATION_PATTERNS = [
    r"order confirmation", r"thank you for your order",
    r"order number", r"your order is confirmed",
]
# NOTE: no bare "security code" — checkout CVV field
# says that, and bot filled OTP into CVV (2026-12-24).
TWO_FA_PATTERNS = [
    r"enter one-time code", r"we sent a one-time code",
    r"enter the verification code",
]

ADD_TO_CART_NAMES = [r"add to cart", r"add to basket"]
CHECKOUT_NAMES = [r"^checkout$", r"proceed to checkout", r"go to checkout"]
# Order matters: most specific first. "Other payment options" is how
# Best Buy hides PayPal behind the card form on some checkouts.
PAYPAL_NAMES = [r"checkout with paypal", r"pay with paypal",
                r"paypal checkout", r"^paypal$",
                r"other payment options"]
# PayPal's own confirm step is "Complete purchase" (COMPLETE_PURCHASE
# flow) or "Continue" -> merchant review -> "Place order" (CONTINUE
# flow); generic "continue" stays last so it never wins early.
CONFIRM_NAMES = [r"complete purchase", r"confirm and pay",
                 r"confirm payment", r"agree and continue",
                 r"pay now", r"place (your )?order", r"^continue$"]
# Address-jig override: always the as-entered/original option, never
# "use suggested address". Exact dialog wording first.
KEEP_ADDRESS_NAMES = [r"use (the )?address as entered",
                      r"use (my |the )?original address",
                      r"keep (my |the )?address as entered",
                      r"keep (my |the )?original address",
                      r"use (the )?address (as )?entered",
                      r"keep (my )?address",
                      r"continue with (the )?entered address",
                      r"use this address",
                      r"continue with this address"]
SUGGESTED_ADDRESS_NAMES = [r"use (the )?suggested address"]
ADDRESS_VERIFY_PATTERNS = [
    r"verify your address", r"address suggestion",
    r"use (the )?suggested address", r"suggested address",
    r"use (the )?address as entered",
]
CHECKOUT_PATTERNS = [
    r"payment information", r"review (your )?order",
    r"place (your )?order", r"shipping address",
    r"delivery address", r"continue to payment",
    r"order summary",
]

# --- Fulfillment (pickup/delivery): LIVE-CAPTURED 2026-12-24 -------
# Captured by inspection from a signed-in Chrome (product page, cart,
# signed-in pickup checkout /checkout/c/fast-track). Radio-card pair
# in group 'Item Availability' (cart); accessible names are dynamic
# after an en-dash: 'Pickup – FREE Today', 'Shipping – FREE Sat,
# Dec 26'. Fallback wording after the live patterns is fixture-only.
PICKUP_NAMES = [r"^pickup\s*[\u2013\u2014-]", r"store pickup",
                r"pickup at", r"^pickup$", r"pick up in store"]
DELIVERY_NAMES = [r"^shipping\s*[\u2013\u2014-]", r"^shipping$",
                  r"ship to", r"home delivery", r"^delivery$"]
# Checkout (pickup selected) offers button 'Switch to shipping';
# shipping selected offers 'Switch to pickup' (both live-captured
# 2026-12-24, guest + signed-in). Presence of one switch button
# means the OTHER fulfillment is currently selected. 'Switch to
# pickup' opens the store drawer (dialog 'Select a store to see
# local inventory and pricing', heading 'Select Pickup Location').
SWITCH_TO_SHIPPING_NAMES = [r"^switch to shipping$"]
SWITCH_TO_PICKUP_NAMES = [r"^switch to pickup$"]
# Shipping details speed radios (live-captured guest 2026-12-24):
# accessible names 'Standard Shipping \u2013 $5.49' / 'Express
# Shipping \u2013 ...' (en-dash + dynamic price tail). No separate
# Continue in that section; Payment is already expanded below.
SHIPPING_SPEED_NAMES = {
    "standard": [r"^standard shipping\s*[\u2013\u2014-]"],
    "express": [r"^express shipping\s*[\u2013\u2014-]"],
}
# --- Guest checkout: entry + Contact info LIVE-CAPTURED 2026-12-24 -
# Checkout sign-in step (/identity/signin?token=...): heading
# 'Sign In', textbox 'Phone number or email address', button
# 'Continue', guest LINK exact text 'Continue as Guest' ->
# /checkout/r/standard (token params vary, never hard-code). No
# guest email field on that step. 'Continue as Guest' ROLE VARIES
# between renders: sometimes a link, sometimes a button (under a
# 'New Customers' heading) -- match exact text across both roles
# (click_by_names tries button then link). Guest checkout
# (/checkout/c/standard) is a numbered accordion, only section 1
# expanded: '1 Contact info' with textbox 'Email address', textbox
# 'Phone number' (both required, validation alerts 'Please enter a
# valid email address.' / '...phone number.'), button 'Continue'
# (only one on the page). Later sections stay collapsed until
# section 1 completes: pickup = '2 Pickup details',
# '3 Payment method'; shipping = '2 Shipping address',
# '3 Shipping details', '4 Payment method'. TWO 'Place order'
# buttons in both guest variants (main column first in DOM,
# summary column second, both enabled, exact text) -- a bare
# getByRole exact would strict-mode fail; always use .first()
# (click_by_names does) or filter visible + first.
# Sections behind Contact-info Continue LIVE-CAPTURED 2026-12-24
# (signed-out guest, inspection only): shipping address exact
# labels in GUEST_FIELD_LABELS below (State is a native-select
# combobox of state codes, checkbox 'Text me updates about my
# order.', button 'Continue'; collapsed form has 'Change');
# shipping details speed radios + 'Switch to pickup'; payment
# textbox 'Card number' is initially the ONLY card field rendered
# (plus buttons 'Pay with two cards', 'Add gift card, store
# credit or discount code', PayPal iframe 'PayPal' with link
# 'PayPal Checkout'). Typing a card number (auto-groups in 4s,
# brand detection) immediately reveals textbox 'Expiration date'
# (placeholder 'MM/YY') and textbox 'Security code' (placeholder
# 'CVV'), exact labels, plus heading 'Billing address' (h4) with
# button 'Add new' exact and possibly a saved billing-address
# button; NO name-on-card field, NO same-as-shipping checkbox.
# Extra fields stay visible after clearing the card number.
# Pickup details 'Switch to shipping', radio
# 'In-Store' exact, 'Pickup location'/'Pickup person' h3s, three
# 'Change' buttons (scope by section); pickup-person Change opens
# dialog 'Edit Pickup Person' (textbox 'First name'/'Last name'/
# 'Email address'/'Phone number', button 'Confirm', button
# 'Close').
# STILL UNVERIFIED live: billing-address input fields (only
# after clicking 'Add new', not captured) and per-store select
# rows -- wording-based patterns below, NEEDS_MANUAL when absent,
# never claimed proven. Expiry/security-code labels ARE captured.
# Raw id/class/data-* attributes were not capturable via the
# browser view; accessible-name (label/role) locators are used,
# which Playwright supports natively. Do not invent attributes.
GUEST_NAMES = [r"^continue as guest$", r"continue as guest",
               r"checkout as guest", r"guest checkout"]
GUEST_CONTACT_LABELS = {"email": "Email address",
                        "phone": "Phone number"}
GUEST_VALIDATION_ALERTS = [
    "please enter a valid email address",
    "please enter a valid phone number",
]
# Pickup person dialog (live-captured): exact labels + buttons.
PICKUP_PERSON_DIALOG = "Edit Pickup Person"
PICKUP_PERSON_LABELS = {"first_name": "First name",
                        "last_name": "Last name",
                        "email": "Email address",
                        "phone": "Phone number"}
# Shipping-address section extras (live-captured).
SHIPPING_TEXT_UPDATES_LABEL = "Text me updates about my order."
# Wording that means the option is shown but cannot be chosen.
FULFILLMENT_UNAVAILABLE = [
    r"unavailable", r"not available", r"sold out",
    r"out of stock", r"no stores", r"cannot be shipped",
]
# Store drawer (live-captured): cart button 'Check other stores',
# PDP button 'Check other locations', guest 'Switch to pickup';
# dialog 'Select a store to see local inventory and pricing',
# heading 'Choose Pickup Store' (cart) / 'Select Pickup Location'
# (guest checkout), textbox 'Zip or City, State', button 'Go!',
# tab 'Best Buy stores', button 'Close'.
STORE_SEARCH_NAMES = [r"^check other stores$",
                      r"^check other locations$",
                      r"find a store", r"change store",
                      r"select (a )?store", r"choose (a )?store"]
STORE_ZIP_LABELS = ["Zip or City, State"]
# Per-store select button: UNVERIFIED (store rows never rendered
# during capture). No matching row -> NEEDS_MANUAL, never guess.
# Live 2026-12-26 product drawer: button[data-store-id]
# 'Pick up here' inside .sam-show (see pick_store_js).
STORE_SELECT_NAMES = [r"^pick up here$", r"select this store",
                      r"make this my store",
                      r"use this store", r"^select$"]
CONTINUE_NAMES = [r"continue to payment", r"continue to review",
                  r"^continue$", r"review (your )?order"]

# Guest fields. Exact live-captured label first (worker tries
# fill_by_label exact, then non-exact), CSS fallbacks after.
# LIVE-CAPTURED 2026-12-27 (guest checkout /checkout/c/standard,
# test card typed then cleared, no order): Payment method shows
# ONLY textbox 'Card number' first; typing it reveals textbox
# 'Expiration date' (MM/YY), textbox 'Security code' (CVV),
# h4 'Billing address' INLINE (no 'Add new' in this render),
# textbox 'First name'/'Last name', combobox 'Address'
# (autocomplete), button '+ Add Apt #, Suite, Floor (optional)'
# -> textbox accessible name 'addressLine2', textbox 'City',
# combobox 'State' (2-letter codes), textbox 'ZIP code'.
# No name-on-card, no same-as checkbox. Button 'Place order'.
# (Account checkout payment section IS live-captured: heading
# 'Payment method', saved card masked, textbox 'Security code'
# required, 'Place order' button twice with that exact text.)
GUEST_FIELD_LABELS = {
    "email": ["Email address", "Email"],
    "first_name": ["First name"],
    "last_name": ["Last name"],
    "phone": ["Phone number", "Phone"],
    "address_line1": ["Address", "Street address", "Address line 1"],
    "address_line2": ["addressLine2",
                      "Apartment, suite, unit, floor, etc. (optional)",
                      "Address line 2", "Apt, suite, etc. (optional)"],
    "city": ["City"],
    "state": ["State"],
    "zip": ["ZIP Code", "ZIP code", "Postal code"],
    "card_number": ["Card number"],  # exact live label; only
    # card field rendered until a number is typed
    "card_expiry": ["Expiration date"],  # exact, placeholder MM/YY
    "card_cvv": ["Security code"],  # exact, placeholder CVV
    "card_name": ["Name on card", "Cardholder name"],
}
GUEST_FIELD_CSS = {
    "email": ["input[type='email']", "input[name='email']",
              "input[autocomplete='email']"],
    "first_name": ["input[autocomplete='given-name']",
                   "input[name*='first' i]"],
    "last_name": ["input[autocomplete='family-name']",
                  "input[name*='last' i]"],
    "phone": ["input[type='tel']", "input[autocomplete='tel']"],
    "address_line1": ["input[autocomplete='address-line1']",
                      "input[name*='address' i]"],
    "address_line2": ["input[name='addressLine2']",
                      "input[autocomplete='address-line2']"],
    "city": ["input[autocomplete='address-level2']",
             "input[name*='city' i]"],
    "state": ["select[autocomplete='address-level1']",
              "input[autocomplete='address-level1']",
              "select[name*='state' i]"],
    "zip": ["input[autocomplete='postal-code']",
            "input[name*='zip' i]"],
    "card_number": ["input[autocomplete='cc-number']",
                    "input[name*='card' i][name*='number' i]",
                    "#card-number"],
    "card_expiry": ["input[autocomplete='cc-exp']",
                    "input[name*='expir' i]"],
    "card_cvv": ["#cvv", "input[name='cvv']",
                 "input[autocomplete='cc-csc']"],
    "card_name": ["input[autocomplete='cc-name']",
                  "input[name*='name-on-card' i]"],
    "pickup_zip": ["#sam-input", "input[name*='zip' i]", "input[placeholder*='ZIP' i]",
                   "input[autocomplete='postal-code']"],
}


def fulfillment_names(fulfillment: str) -> list[str]:
    return PICKUP_NAMES if fulfillment == "pickup" else DELIVERY_NAMES


def fulfillment_available(text: str, fulfillment: str) -> bool:
    """True when page text offers the fulfillment option and does not
    mark it unavailable on the same line. Fixture-tested; the live
    wording still needs capture (see note above)."""
    patterns = fulfillment_names(fulfillment)
    for line in (text or "").splitlines():
        lowered = line.strip().lower()
        if not lowered:
            continue
        if any(re.search(p, lowered) for p in patterns):
            if any(re.search(p, lowered)
                   for p in FULFILLMENT_UNAVAILABLE):
                continue
            return True
    return False


def shipping_speed_names(speed: str) -> list[str]:
    return SHIPPING_SPEED_NAMES.get(speed or "standard",
                                    SHIPPING_SPEED_NAMES["standard"])


def guest_option_available(text: str) -> bool:
    lowered = (text or "").lower()
    return any(re.search(p, lowered) for p in GUEST_NAMES)


CSS_FALLBACKS = {
    # Exact testids from the live-verified Tampermonkey bot
    # (pythonicoperator/Best-Buy-Auto-Buyer): the PDP button carries
    # the SKU, carousel/upsell buttons must never be clicked.
    "add_to_cart": ["button[data-testid^='pdp-add-to-cart-']",
                    "button.add-to-cart-button",
                    "[data-testid='add-to-cart']",
                    "button[data-button-state='ADD_TO_CART']"],
    "checkout": ["button[data-testid='checkout__btn']",
                 "button.checkout-button",
                 "[data-testid='checkout-button']"],
    # Live cart PayPal smart button (selector from
    # operator 2026-12-22): iframe inside container.
    "paypal": [".paypal-button__cart-container iframe",
               "iframe[title='PayPal']",
               ".paypal-buttons iframe",
               "[data-testid='paypal-button']",
               "[data-testid*='paypal']",
               "button[aria-label*='PayPal']",
               "[data-funding-source='paypal']",
               "input[value='paypal']",
               "button.paypal-button",
               "iframe[src*='paypal.com']"],
    "email": ["input[type='email']", "input[name='email']", "#fld-e"],
    "password": ["input[type='password']", "#fld-p1"],
    "code": ["input[name='code']", "input[autocomplete='one-time-code']",
             "input[inputmode='numeric']"],
}


def detect_page_kind(url: str, text: str) -> PageKind:
    lowered_url = (url or "").lower()
    lowered = (text or "").lower()
    if "paypal.com" in lowered_url or "paypal" in lowered_url.rsplit("/", 1)[-1]:
        return PageKind.PAYPAL
    if any(re.search(p, lowered) for p in ADDRESS_VERIFY_PATTERNS):
        return PageKind.ADDRESS_VERIFY
    if any(re.search(p, lowered) for p in MANUAL_PATTERNS):
        return PageKind.MANUAL
    if any(re.search(p, lowered) for p in CONFIRMATION_PATTERNS):
        return PageKind.CONFIRMATION
    if any(re.search(p, lowered) for p in QUEUE_PATTERNS) and "add to cart" not in lowered:
        return PageKind.QUEUE
    if any(re.search(p, lowered) for p in TWO_FA_PATTERNS):
        return PageKind.TWO_FA
    if "sign in" in lowered and ("password" in lowered or "/identity" in lowered_url
                                 or "signin" in lowered_url):
        return PageKind.SIGNIN
    if "/cart" in lowered_url or "your cart" in lowered or "shopping cart" in lowered:
        return PageKind.CART
    if "checkout" in lowered_url or any(
            re.search(p, lowered) for p in CHECKOUT_PATTERNS):
        return PageKind.CHECKOUT
    if "add to cart" in lowered:
        return PageKind.PRODUCT
    return PageKind.UNKNOWN


def parse_price(text: str) -> float | None:
    text = text or ""
    # Cart header can show "$0.00" before totals render (live
    # 2026-12-21); zero is never a real total, skip it. Prefer a
    # labelled total/subtotal with a positive amount.
    for label in (r"\b(?:order\s+total|estimated\s+total|total)\b"
                  r"[^$\d]{0,40}\$?\s*([\d,]+\.\d{2})",
                  r"subtotal[^$\d]{0,40}\$?\s*([\d,]+\.\d{2})"):
        for match in re.finditer(label, text, re.IGNORECASE):
            value = float(match.group(1).replace(",", ""))
            if value > 0:
                return value
    prices = [float(m.replace(",", ""))
              for m in re.findall(r"\$\s*([\d,]+\.\d{2})", text)]
    prices = [v for v in prices if v > 0]
    if prices:
        return max(prices)
    match = re.search(r"\b([\d,]+\.\d{2})\s*(?:USD|dollars)\b",
                      text, re.IGNORECASE)
    return float(match.group(1).replace(",", "")) if match else None


def parse_sku(text: str, url: str = "") -> str | None:
    match = re.search(r"SKU[:\s#]*(\d{5,})", text or "", re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"/(\d{6,})(?:\.p|/|$)", url or "")
    return match.group(1) if match else None


def parse_order_number(text: str) -> str | None:
    match = re.search(r"order (?:number|#)[:\s#]*([A-Z0-9-]{5,})",
                      text or "", re.IGNORECASE)
    return match.group(1) if match else None
