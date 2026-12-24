"""Shipping address handling.

The address the client entered is submitted exactly as entered. If Best
Buy suggests a normalised version, the worker chooses "keep as entered"
when the page offers it. The server may still store its own format, so
the final address shown at checkout is compared and logged, and a major
mismatch aborts the task before payment.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Address:
    name: str = ""
    line1: str = ""
    line2: str = ""
    city: str = ""
    state: str = ""
    zip: str = ""
    phone: str = ""

    def as_text(self) -> str:
        parts = [self.name, self.line1, self.line2,
                 f"{self.city}, {self.state} {self.zip}".strip(", ")]
        return ", ".join(p for p in parts if p)


def _normalise(text: str) -> str:
    text = text.lower()
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    replacements = {
        "street": "st", "avenue": "ave", "road": "rd", "drive": "dr",
        "apartment": "apt", "suite": "ste", "boulevard": "blvd",
        "lane": "ln", "court": "ct", "place": "pl", "parkway": "pkwy",
        "highway": "hwy", "circle": "cir", "terrace": "ter",
        "north": "n", "south": "s", "east": "e", "west": "w",
        "northeast": "ne", "northwest": "nw", "southeast": "se",
        "southwest": "sw", "unit": "apt", "room": "rm",
    }
    words = [replacements.get(w, w) for w in text.split()]
    return " ".join(words)


def compare_addresses(entered: Address, shown_text: str) -> str:
    """Return 'match', 'minor' (formatting only) or 'major'."""
    shown = _normalise(shown_text)
    house_number = re.search(r"\d+", entered.line1)
    zip5 = entered.zip.strip()[:5]
    if house_number and house_number.group() not in shown:
        return "major"
    if zip5 and zip5 not in shown_text:
        return "major"
    if entered.city and _normalise(entered.city) not in shown:
        return "major"
    if not jig_preserved(entered, shown_text):
        # Best Buy standardisation dropped/changed the unit jig
        # (Suite B / Apt 1) — that is exactly what must not happen.
        return "major"
    entered_norm = _normalise(f"{entered.line1} {entered.line2}")
    if entered_norm and entered_norm in shown:
        return "match"
    return "minor"


# --- Address-jig override helpers -------------------------------------
# Best Buy (like most US checkouts) runs USPS-style standardisation and
# may show a "Verify your address" dialog: a suggested normalised
# address vs the address as entered. The client's jig (Suite B, Apt 1,
# unit suffixes) must survive, so the worker always picks the
# as-entered option and then verifies the jig token is still shown.

_KEEP_AS_ENTERED_PATTERNS = [
    r"use (the )?address as entered",
    r"use (my |the )?original address",
    r"keep (my |the )?address as entered",
    r"keep (my |the )?original address",
    r"use (the )?entered address",
    r"continue with (the )?entered address",
]
_SUGGESTED_PATTERNS = [
    r"use (the )?suggested address",
    r"verify your address",
    r"address suggestion",
    r"we (found|recommend) (a |the )?(suggested|standardised|standardized)",
    r"suggested address",
]


def detect_address_suggestion(text: str) -> dict:
    """Detect a Best Buy address-verification / suggestion dialog.

    Returns {"suggestion_shown": bool, "keep_as_entered_offered": bool}.
    The worker should click keep-as-entered whenever it is offered and
    never click the suggested-address option.
    """
    lowered = (text or "").lower()
    return {
        "suggestion_shown": any(
            re.search(p, lowered) for p in _SUGGESTED_PATTERNS),
        "keep_as_entered_offered": any(
            re.search(p, lowered) for p in _KEEP_AS_ENTERED_PATTERNS),
    }


_UNIT_WORDS = {"apt", "apartment", "ste", "suite", "unit", "rm", "room",
               "fl", "floor", "dept", "bldg", "trlr", "lot", "spc"}


def jig_tokens(address: Address) -> list[str]:
    """The unit/jig identifiers that must survive standardisation.

    E.g. line2 "Suite B" -> ["b"], "Apt 1" -> ["1"], "#4C" -> ["4c"].
    """
    tokens: list[str] = []
    for part in (address.line2, address.line1):
        words = _normalise(part).split()
        for i, word in enumerate(words):
            if word in _UNIT_WORDS and i + 1 < len(words):
                tokens.append(words[i + 1])
        match = re.search(r"#\s*([a-z0-9]+)", part.lower())
        if match:
            tokens.append(match.group(1))
    return tokens


def jig_preserved(address: Address, shown_text: str) -> bool:
    """True when every jig/unit token still appears in shown text."""
    tokens = jig_tokens(address)
    if not tokens:
        return True
    shown_words = set(_normalise(shown_text).split())
    return all(t in shown_words for t in tokens)


_STATE_NAMES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar",
    "california": "ca", "colorado": "co", "connecticut": "ct",
    "delaware": "de", "florida": "fl", "georgia": "ga", "hawaii": "hi",
    "idaho": "id", "illinois": "il", "indiana": "in", "iowa": "ia",
    "kansas": "ks", "kentucky": "ky", "louisiana": "la", "maine": "me",
    "maryland": "md", "massachusetts": "ma", "michigan": "mi",
    "minnesota": "mn", "mississippi": "ms", "missouri": "mo",
    "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm",
    "new york": "ny", "north carolina": "nc", "north dakota": "nd",
    "ohio": "oh", "oklahoma": "ok", "oregon": "or", "pennsylvania": "pa",
    "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt",
    "virginia": "va", "washington": "wa", "west virginia": "wv",
    "wisconsin": "wi", "wyoming": "wy",
    "district of columbia": "dc",
}
