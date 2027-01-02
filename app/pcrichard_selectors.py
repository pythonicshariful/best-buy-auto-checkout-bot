"""P.C. Richard & Son (pcrichard.com) selectors.

Live-captured 2027-01-02 in a real Chrome (no order/payment/
sign-in; placeholder guest data only): product/cart/checkoutlogin/
guest delivery+pickup/payment-stage wording below is from that
capture. DOM id/name attributes were NOT exposed, so locators are
label/text/role-based; every id/name CSS fallback is UNVERIFIED.
Still unverified: account saved payment methods, exact final
Place Order button text (needs card entry), whether card fields
are iframed (appeared main-page), post-payment pickup-person
fields. Update THIS file when those are captured — the worker
flow in app/worker.py reads everything from here.

Design rule (same as Best Buy): text/role/label locators first, CSS
fallbacks after, and any step that cannot find its element parks
the task as NEEDS_MANUAL instead of guessing a click. Nothing here
may be described as live-proven until a real pcrichard.com run
(dry-run first, then a test-card live run) has passed.
"""
from __future__ import annotations

import re

SITE = "pcrichard"
SITE_NAME = "P.C. Richard & Son"
HOME_URL = "https://www.pcrichard.com/"
DOMAIN = "pcrichard.com"

# Model-number entry point. Product URLs are /<slug>/<MODEL>.html
# (live-captured); a bare model number goes through site search
# (/search?q={model}, live-captured) and the worker clicks the
# result whose link/text contains the model.
SEARCH_URL_TEMPLATE = "https://www.pcrichard.com/search?q={model}"
MODEL_URL_TEMPLATE = "https://www.pcrichard.com/{model}.html"
CART_URL = "https://www.pcrichard.com/cart"
# SECURE CHECKOUT lands here (returning sign-in + guest email).
CHECKOUT_LOGIN_URL = "https://www.pcrichard.com/checkoutlogin"
# Single-page accordion: ?stage=shipping|deliveryMethods|payment
CHECKOUT_URL = "https://www.pcrichard.com/checkoutbegin"
# Account sign-in is email-first: email -> CONTINUE -> password.
SIGNIN_URL = "https://www.pcrichard.com/login?rurl=1"

# A model/SKU as typed by the user: letters, digits, dash, dot,
# underscore, slash (e.g. HADSKABAH, RS2474S3RH1, OLED65C4PUA).
MODEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{1,63}$")

# --- popups / banners ------------------------------------------------
# Cookie/newsletter/zip popups: close or accept-cookie only. Never
# click a generic "Accept" that could accept an offer/financing.
POPUP_CLOSE_NAMES = [r"^close$", r"^no thanks$", r"^not now$",
                     r"accept cookies", r"^accept all cookies$",
                     r"^got it$"]

# --- bot block page --------------------------------------------------
# Bare pcrichard.com initially returned 403 "Web Page Blocked";
# www loaded after a wait. Detect and park NEEDS_MANUAL with the
# tab open — never retry-loop hammering a block page.
BLOCK_MARKERS = ["web page blocked", "403 forbidden",
                 "access to this page is denied",
                 "request blocked"]

# --- product page ----------------------------------------------------
# Exact button text "ADD TO CART" (live-captured); qty is a
# spinbutton with - / + steppers; fulfillment box reads
# "Delivery to {ZIP}" with a "CHANGE" button.
ADD_TO_CART_NAMES = [r"^add to cart$", r"add to cart"]
# ADD TO CART opens a mini-cart drawer (no warranty popup):
# "Added to Cart", "CONTINUE SHOPPING", "GO TO CART & CHECKOUT".
MINI_CART_MARKERS = ["added to cart"]
GO_TO_CART_NAMES = [r"go to cart & checkout", r"^go to cart$",
                    r"^view cart$", r"view shopping cart"]
ADD_TO_CART_CSS = ["button#product-addtocart-button",
                   "button.action.tocart",
                   "button[title='Add to Cart']",
                   "[data-testid='add-to-cart']"]
ADDED_TEXT_MARKERS = ["added to cart", "item added", "in your cart",
                      "view cart", "go to cart", "cart subtotal"]
OUT_OF_STOCK_MARKERS = ["out of stock", "sold out",
                        "currently unavailable", "not available online"]
QUANTITY_LABELS = ["Qty", "Quantity"]
QUANTITY_CSS = ["input[type='number']", "input#qty",
                "input[name='qty']", "input[title='Qty']",
                "select[name='qty']"]  # id/name unverified

# Warranty / protection-plan / installation upsells: always decline.
# Order matters: most explicit "no" first; bare "continue" last and
# only inside an upsell dialog (worker scopes it by marker text).
UPSELL_MARKERS = ["protection plan", "extended warranty",
                  "warranty", "installation", "add protection",
                  "service plan", "generations+"]
UPSELL_DECLINE_NAMES = [r"no,? thanks", r"^decline$",
                        r"no protection", r"without (a )?protection",
                        r"without (the )?plan", r"^skip$",
                        r"continue without", r"^no$"]

# --- cart -------------------------------------------------------------
VIEW_CART_NAMES = GO_TO_CART_NAMES
# Exact cart checkout button "SECURE CHECKOUT" (live-captured).
# A PayPal express button is also present — never clicked here.
CHECKOUT_NAMES = [r"^secure checkout$", r"secure checkout",
                  r"^checkout$", r"proceed to checkout"]
CHECKOUT_CSS = ["button.action.primary.checkout",
                "a.action.primary.checkout",
                "[data-testid='checkout-button']"]
REMOVE_NAMES = [r"^remove$", r"remove item", r"^delete$"]
CART_EMPTY_MARKERS = ["your cart is empty", "shopping cart is empty",
                      "cart is empty", "no items in your cart"]

# --- sign-in / guest entry -------------------------------------------
# /checkoutlogin (live-captured): returning form "Email Address *"
# + "Password *" + "SIGN IN"; guest section "Checkout as a Guest"
# with its own "Email Address *" and "CONTINUE AS GUEST" button.
# The two email fields share a label: guest = LAST, returning =
# FIRST.
GUEST_NAMES = [r"^continue as guest$", r"continue as guest",
               r"checkout as a guest", r"checkout as guest"]
SIGNIN_NAMES = [r"^sign in$", r"^log in$"]
EMAIL_LABELS = ["Email Address *", "Email Address", "Email"]
PASSWORD_LABELS = ["Password *", "Password"]
EMAIL_CSS = ["input[type='email']", "input[name='login[username]']",
             "input#email", "input[autocomplete='email']"]
PASSWORD_CSS = ["input[type='password']", "input[name='login[password]']",
                "input#pass", "input[autocomplete='current-password']"]
# Strong markers only: a "My Account" header link shows
# even when signed out, so it proves nothing.
SIGNED_IN_MARKERS = ["sign out", "log out", "welcome,"]
SIGNIN_ERROR_MARKERS = ["invalid login", "incorrect email or password",
                        "account sign-in was incorrect",
                        "please check your email and password"]

# --- fulfillment -------------------------------------------------------
# Cart fulfillment (live-captured): after ZIP is set via the
# "Change your location" modal (placeholder "Enter ZIP Code",
# button "UPDATE"), per-item radios "In-Store Pickup" (auto-
# checked, "Pickup at {store} / FREE / More Locations") and
# "Parcel Delivery". "More Locations" opens "Select Pickup
# Location" (ZIP + "SEARCH", store radios, "CANCEL"/"UPDATE").
PICKUP_NAMES = [r"^in-store pickup$", r"in-store pickup",
                r"store pickup", r"pick up in store"]
DELIVERY_NAMES = [r"^parcel delivery$", r"parcel delivery",
                  r"home delivery", r"^delivery$"]
CHANGE_LOCATION_NAMES = [r"^change$"]
ZIP_UPDATE_NAMES = [r"^update$"]
MORE_LOCATIONS_NAMES = [r"more locations"]
STORE_SEARCH_NAMES_LIVE = [r"^search$"]
ZIP_LABELS = ["Enter ZIP Code", "Delivery ZIP Code",
              "ZIP Code *", "ZIP Code"]
ZIP_CSS = ["input[name='postcode']", "input[placeholder*='ZIP' i]",
           "input[autocomplete='postal-code']",
           "input[name*='zip' i]"]
STORE_SEARCH_NAMES = [r"find (a )?store", r"search stores",
                      r"check availability", r"^search$",
                      r"find stores"]
STORE_SELECT_NAMES = [r"^select( this)? store$", r"pick up here",
                      r"select this location", r"^select$",
                      r"choose this store"]
FULFILLMENT_UNAVAILABLE = [r"unavailable", r"not available",
                           r"out of stock", r"no stores"]

# --- checkout form fields ---------------------------------------------
# Same field keys as the guest payload / Best Buy GUEST_FIELD_LABELS
# so the worker fill machinery is shared. Labels are the wording a
# Magento-style checkout normally uses; exact live labels pending.
# Delivery Address stage labels are live-captured with trailing
# " *": First Name*, Last Name*, Address 1* (autocomplete can
# overwrite City/State — worker re-verifies after fill), Address 2,
# City*, State* combobox (NY/NJ/CT/PA pinned first, not all 50),
# ZIP Code*, Phone Number* (strict validation: 555/toll-free
# numbers are rejected). Payment labels live-captured: Card
# Number*, Expiration Date* (placeholder "MM / YY"), Security
# Code*, Name on Card*.
FIELD_LABELS = {
    "email": ["Email Address *", "Email Address", "Email"],
    "first_name": ["First Name *", "First Name", "First name"],
    "last_name": ["Last Name *", "Last Name", "Last name"],
    "phone": ["Phone Number *", "Phone Number", "Phone"],
    "address_line1": ["Address 1 *", "Address 1",
                      "Street Address", "Address Line 1"],
    "address_line2": ["Address 2", "Address Line 2"],
    "city": ["City *", "City"],
    "state": ["State *", "State", "State/Province"],
    "zip": ["ZIP Code *", "ZIP Code", "ZIP/Postal Code"],
    "card_number": ["Card Number *", "Card Number",
                    "Credit Card Number"],
    "card_expiry": ["Expiration Date *", "Expiration Date",
                    "Expiry Date"],
    "card_cvv": ["Security Code *", "Security Code",
                 "Card Verification Number", "CVV", "CVC"],
    "card_name": ["Name on Card *", "Name on Card",
                  "Cardholder Name"],
}
FIELD_CSS = {
    "email": ["input[type='email']", "input[autocomplete='email']",
              "input[name='username']"],
    "first_name": ["input[autocomplete='given-name']",
                   "input[name='firstname']"],
    "last_name": ["input[autocomplete='family-name']",
                  "input[name='lastname']"],
    "phone": ["input[type='tel']", "input[autocomplete='tel']",
              "input[name='telephone']"],
    "address_line1": ["input[autocomplete='address-line1']",
                      "input[name='street[0]']"],
    "address_line2": ["input[autocomplete='address-line2']",
                      "input[name='street[1]']"],
    "city": ["input[autocomplete='address-level2']",
             "input[name='city']"],
    "state": ["select[autocomplete='address-level1']",
              "select[name='region_id']", "input[name='region']"],
    "zip": ["input[autocomplete='postal-code']",
            "input[name='postcode']"],
    "card_number": ["input[autocomplete='cc-number']",
                    "input[name*='card' i][name*='number' i]"],
    "card_expiry": ["input[autocomplete='cc-exp']",
                    "input[name*='expir' i]",
                    "select[name*='exp' i][name*='month' i]"],
    "card_cvv": ["input[autocomplete='cc-csc']",
                 "input[name*='cvv' i]", "input[name*='cvc' i]"],
    "card_name": ["input[autocomplete='cc-name']"],
}
# Expiry may be split month/year selects (Magento default). The
# worker tries the single field first, then these.
EXPIRY_MONTH_CSS = ["select[name*='exp' i][name*='month' i]",
                    "select[id*='exp' i][id*='month' i]"]
EXPIRY_YEAR_CSS = ["select[name*='exp' i][name*='year' i]",
                   "select[id*='exp' i][id*='year' i]"]

# Billing same-as-shipping checkbox wording.
# Pre-checked on the delivery path (live-captured); unchecking
# reveals full Billing Address fields incl. Phone. The worker
# checks its state and only clicks when unchecked.
SAME_AS_SHIPPING_NAMES = [
    r"billing address is the same as shipping address",
    r"same as shipping"]

# Checkout stage buttons (live-captured, exact).
CONTINUE_TO_DELIVERY_NAMES = [r"^continue to delivery method$"]
CONTINUE_TO_PAYMENT_NAMES = [r"^continue to payment$"]
CONTINUE_NAMES = [r"^continue$"]
# Delivery Method radios (live-captured): Economy Ground FREE
# (pre-checked), 3 Day, 2nd Day (prices/dates vary). Standard =
# cheapest/free; express = fastest named option.
DELIVERY_METHOD_STANDARD = [r"economy ground", r"free"]
DELIVERY_METHOD_EXPRESS = [r"2nd day", r"next day", r"express",
                           r"3 day"]
# Payment stage (live-captured): "Select Payment Method" radios
# Credit Card / P.C. Richard & Son Credit Card / PayPal / Affirm,
# none pre-selected. Credit Card reveals the card fields + a
# "CONTINUE" button (disabled until complete). Dry-run stops
# BEFORE that CONTINUE. Card fields appeared main-page (no
# frames listed) but that is not conclusive: worker tries the
# main page first, then frames.
PAYMENT_CARD_NAMES = [r"^credit card$"]
SAVED_CARD_MARKERS = ["saved card", "ending in", "card on file"]
# Address verification modal (live-captured): unverifiable ->
# only "EDIT ADDRESS", NO use-as-entered override (worker must
# park NEEDS_MANUAL). Near-match -> radios "Use Address as
# Entered:" vs "Use Suggested Address:" (suggested pre-checked)
# + "EDIT ADDRESS"/"CONTINUE"; choose as-entered only on exact
# buyer-address match, else NEEDS_MANUAL.
ADDRESS_VERIFY_MARKERS = ["verify your address",
                          "address verification",
                          "use suggested address",
                          "use address as entered"]
USE_AS_ENTERED_NAMES = [r"use address as entered"]
EDIT_ADDRESS_NAMES = [r"^edit address$"]
# Final submit text NOT verified (needs card entry; Place Order
# accordion is greyed until payment CONTINUE). Likely texts only,
# NEEDS_MANUAL fallback; never clicked in dry-run.
PLACE_ORDER_NAMES = [r"^place order$", r"place your order",
                     r"^submit order$", r"complete order"]
PLACE_ORDER_CSS = ["button.action.primary.checkout",
                   "button[title='Place Order']",
                   "[data-testid='place-order']"]

CONFIRMATION_MARKERS = ["thank you for your order",
                        "order confirmation",
                        "your order has been placed",
                        "order number", "order #",
                        "your order is confirmed"]
DECLINE_MARKERS = ["declined", "card was declined",
                   "payment could not", "unable to process",
                   "please enter a valid card", "check your card",
                   "payment failed", "transaction was declined",
                   "something went wrong"]
MANUAL_MARKERS = ["verify you are human", "captcha",
                  "security check", "unusual activity",
                  "access denied", "are you a robot",
                  "please verify you are not a robot"]


def fulfillment_names(fulfillment: str) -> list[str]:
    return PICKUP_NAMES if fulfillment == "pickup" else DELIVERY_NAMES


def fulfillment_available(text: str, fulfillment: str) -> bool:
    """True when page text offers the fulfillment option without
    marking it unavailable on the same line (fixture-tested)."""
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


def parse_model(text: str, url: str = "") -> str | None:
    """Model number from page text ('Model: HADSKABAH') or from a
    /<slug>/<MODEL>.html product URL."""
    # Live product header: "Item # X | Model # X".
    match = re.search(r"model\s*#\s*"
                      r"([A-Za-z0-9][A-Za-z0-9._/-]{2,})",
                      text or "", re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"model(?:\s*(?:number|no\.?))?[:\s#]*"
                      r"([A-Za-z0-9][A-Za-z0-9._/-]{2,})",
                      text or "", re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"/([A-Za-z0-9][A-Za-z0-9._-]{2,})\.html",
                      url or "")
    return match.group(1) if match else None
