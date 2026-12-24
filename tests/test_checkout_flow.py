"""Checkout / PayPal / address-jig selector + address logic tests."""
import re

from app.address import (Address, compare_addresses,
                         detect_address_suggestion, jig_preserved,
                         jig_tokens)
from app.selectors import (CONFIRM_NAMES, CSS_FALLBACKS,
                           KEEP_ADDRESS_NAMES, PAYPAL_NAMES,
                           SUGGESTED_ADDRESS_NAMES, PageKind,
                           detect_page_kind)

ADDR = Address(name="Test Buyer", line1="123 Main Street",
               line2="Suite B", city="Austin", state="TX", zip="78701")


def _matches(patterns, text):
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def test_jig_tokens_extracted():
    assert jig_tokens(ADDR) == ["b"]
    assert jig_tokens(Address(line1="9 Oak Ave #4C")) == ["4c"]
    assert jig_tokens(Address(line2="Apt 1")) == ["1"]


def test_jig_loss_is_major():
    shown = "123 Main St, Austin, TX 78701"  # Suite B dropped
    assert compare_addresses(ADDR, shown) == "major"
    assert not jig_preserved(ADDR, shown)


def test_jig_kept_match_or_minor():
    shown = "123 MAIN ST STE B AUSTIN TX 78701-1234"
    assert jig_preserved(ADDR, shown)
    assert compare_addresses(ADDR, shown) in ("match", "minor")


def test_wrong_house_or_zip_major():
    assert compare_addresses(
        ADDR, "999 Main St Suite B Austin TX 78701") == "major"
    assert compare_addresses(
        ADDR, "123 Main St Suite B Austin TX 90210") == "major"


def test_detect_address_suggestion_dialog():
    text = ("Verify your address. Suggested address: 123 MAIN ST. "
            "USE SUGGESTED ADDRESS / USE ADDRESS AS ENTERED")
    result = detect_address_suggestion(text)
    assert result["suggestion_shown"]
    assert result["keep_as_entered_offered"]
    assert not detect_address_suggestion("Your cart")["suggestion_shown"]


def test_keep_names_never_match_suggested():
    assert _matches(KEEP_ADDRESS_NAMES, "Use address as entered")
    assert _matches(KEEP_ADDRESS_NAMES, "Use original address")
    assert not _matches(KEEP_ADDRESS_NAMES, "Use suggested address")
    assert _matches(SUGGESTED_ADDRESS_NAMES, "Use suggested address")


def test_paypal_names_coverage():
    for label in ("Checkout with PayPal", "PayPal", "PayPal checkout",
                  "Other payment options"):
        assert _matches(PAYPAL_NAMES, label), label


def test_confirm_names_order_and_coverage():
    for label in ("Complete purchase", "Pay Now", "Place your order",
                  "Continue", "Agree and continue"):
        assert _matches(CONFIRM_NAMES, label), label
    # generic continue must be last resort
    assert CONFIRM_NAMES[-1] == r"^continue$"


def test_paypal_css_fallbacks():
    joined = " ".join(CSS_FALLBACKS["paypal"]).lower()
    assert "paypal" in joined and "aria-label" in joined


def test_page_kind_address_verify():
    kind = detect_page_kind(
        "https://www.bestbuy.com/checkout",
        "Verify your address Use suggested address "
        "Use address as entered")
    assert kind is PageKind.ADDRESS_VERIFY


def test_page_kind_checkout_payment():
    assert detect_page_kind(
        "https://www.bestbuy.com/checkout/r/payment",
        "Payment information Order summary") is PageKind.CHECKOUT
    assert detect_page_kind(
        "https://www.bestbuy.com/review",
        "Review your order Place your order") is PageKind.CHECKOUT


def test_page_kind_paypal_and_confirmation():
    assert detect_page_kind(
        "https://www.paypal.com/checkoutnow", "Complete purchase"
    ) is PageKind.PAYPAL
    assert detect_page_kind(
        "https://www.bestbuy.com/confirmation",
        "Thank you for your order Order number BBY01-123"
    ) is PageKind.CONFIRMATION
