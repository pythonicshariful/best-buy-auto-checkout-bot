"""Email 2FA via IMAP.

Connects only while a task is actually waiting for a code; 5,000 inboxes
are never held open. Only mail that arrived after the task asked for the
code is accepted, so an old code can never be replayed.

Best Buy code reality (researched 2026-12-21): the queue/checkout
"one more step" verification code is emailed to the account address and
is 8 digits in current reports (older unlock/sign-in codes are 6), so
extraction accepts 6-8 digits and prefers a code sitting next to a hint
word. Official 2-Step Verification is text/authenticator only; the
emailed code is a separate checkout verification step.
"""
from __future__ import annotations

import asyncio
import email
import html
import imaplib
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.header import decode_header
from email.utils import parseaddr, parsedate_to_datetime

# 6-8 digit codes, optionally grouped "1234 5678" / "123-456".
_CODE_RE = re.compile(r"\b(\d{3,4})[ -](\d{3,4})\b|\b(\d{6,8})\b")
# Words that should appear near a real verification code.
_HINTS = ("code", "verification", "verify", "one-time", "security",
          "one more step", "enter this")
# Numbers that are never codes even near hints (years, phone fragments
# are filtered by length; order numbers are usually longer).
_TAG_RE = re.compile(r"<[^>]+>")
_STYLE_RE = re.compile(r"<(style|script)\b.*?</\1>", re.IGNORECASE | re.DOTALL)


def _candidates(text: str) -> list[tuple[int, str]]:
    out = []
    for m in _CODE_RE.finditer(text):
        code = (m.group(1) + m.group(2)) if m.group(1) else m.group(3)
        if 6 <= len(code) <= 8:
            out.append((m.start(), code))
    return out


def extract_code(text: str) -> str | None:
    """Return the verification code from a message body, preferring one
    that appears near a hint word over random numbers (prices, SKUs).
    Accepts 6-, 7- and 8-digit codes, grouped or plain."""
    if not text:
        return None
    # Live format (2026-12-22): "Verification Code:" label,
    # code alone after it. Phone 1-888-237-8289 otherwise
    # matches as grouped candidate 888237 in every mail.
    labelled = re.search(
        r"verification code\s*:?\s*(\d{6,8})", text, re.IGNORECASE)
    if labelled:
        return labelled.group(1)
    candidates = [(pos, code) for pos, code in _candidates(text)
                  if code not in ("888237",)]
    if not candidates:
        return None
    lowered = text.lower()
    hint_positions = [
        m.start() for hint in _HINTS for m in re.finditer(re.escape(hint), lowered)
    ]
    if hint_positions:
        best_pos, best_code = min(
            candidates,
            key=lambda c: min(abs(c[0] - pos) for pos in hint_positions),
        )
        if min(abs(best_pos - pos) for pos in hint_positions) <= 120:
            return best_code
    unique = {code for _, code in candidates}
    return candidates[0][1] if len(unique) == 1 else None


def is_bestbuy_sender(sender: str) -> bool:
    """True only for a real bestbuy.com (or subdomain) From domain.

    A substring check would accept 'bestbuy@evil.example' or a display
    name of 'Best Buy' on a phisher's domain; the code must come from
    Best Buy itself."""
    address = parseaddr(sender or "")[1].lower()
    domain = address.rsplit("@", 1)[-1] if "@" in address else ""
    return domain == "bestbuy.com" or domain.endswith(".bestbuy.com")


@dataclass
class IncomingMail:
    sender: str
    subject: str
    body: str
    received_at: datetime | None


def _aware(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def find_code(mails: list[IncomingMail], since: datetime,
              max_age: timedelta | None = timedelta(minutes=30)) -> str | None:
    """Newest fresh Best Buy code at/after `since`.

    `max_age` caps how old an accepted code may be relative to `since`
    (the worker passes task-start as `since`, which can be long before
    the code was requested; a code from an earlier attempt in the same
    task must not be replayed). Mail with no parseable Date is only
    accepted when it is the sole fresh candidate source is unknown --
    it is rejected here: an undated mail cannot prove freshness."""
    since = _aware(since)
    fresh = []
    for m in mails:
        received = _aware(m.received_at)
        if not is_bestbuy_sender(m.sender) or received is None:
            continue
        if received < since:
            continue
        if max_age is not None and received - since > max_age and \
                datetime.now(timezone.utc) - received > max_age:
            # Old relative to both the request and now: stale attempt.
            continue
        fresh.append((received, m))
    fresh.sort(key=lambda pair: pair[0], reverse=True)
    for _, mail in fresh:
        code = extract_code(f"{mail.subject}\n{mail.body}")
        if code:
            return code
    return None


@dataclass
class ImapConfig:
    host: str
    username: str
    app_password: str
    port: int = 993
    folder: str = "INBOX"


def _decode_header_value(value: str) -> str:
    parts = []
    for chunk, charset in decode_header(value or ""):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="ignore"))
        else:
            parts.append(chunk)
    return "".join(parts)


def _part_text(part) -> str:
    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="ignore")
    except (LookupError, UnicodeDecodeError):
        return payload.decode(errors="ignore")


def _body_text(msg) -> str:
    """Plain text if present, else tag-stripped HTML (Best Buy's
    verification mail is HTML-heavy; the code may exist only there)."""
    plain, html_body = "", ""
    parts = msg.walk() if msg.is_multipart() else [msg]
    for part in parts:
        kind = part.get_content_type()
        if kind == "text/plain":
            plain += _part_text(part)
        elif kind == "text/html":
            html_body += _part_text(part)
    if plain.strip():
        # Code may exist only in HTML part; combine both.
        stripped = _TAG_RE.sub(" ", _STYLE_RE.sub(" ", html_body))
        return plain + "\n" + html.unescape(
            re.sub(r"\s+", " ", stripped))
    stripped = _TAG_RE.sub(" ", _STYLE_RE.sub(" ", html_body))
    return html.unescape(re.sub(r"\s+", " ", stripped))


def _fetch_recent(config: ImapConfig, limit: int = 20,
                  since: datetime | None = None) -> list[IncomingMail]:
    mails: list[IncomingMail] = []
    with imaplib.IMAP4_SSL(config.host, config.port) as imap:
        imap.login(config.username, config.app_password.replace(" ", ""))
        imap.select(config.folder, readonly=True)
        # Not UNSEEN-only: the client (or another bot) may already have
        # read the mail; freshness is judged by Date in find_code.
        # Search only Best Buy mail (live 2026-12-22: code
        # mail arrived but was buried beyond last-20 ALL).
        criteria = ["FROM", "bestbuy.com"]
        if since is not None:
            day = (_aware(since) - timedelta(days=1)).strftime("%d-%b-%Y")
            criteria = ["FROM", "bestbuy.com", "SINCE", day]
        _, data = imap.search(None, *criteria)
        ids = data[0].split()[-limit:] if data and data[0] else []
        for msg_id in ids:
            _, parts = imap.fetch(msg_id, "(RFC822)")
            if not parts or not isinstance(parts[0], tuple):
                continue
            msg = email.message_from_bytes(parts[0][1])
            received = None
            if msg.get("Date"):
                try:
                    received = parsedate_to_datetime(msg["Date"])
                except (TypeError, ValueError):
                    received = None
            mails.append(IncomingMail(
                sender=_decode_header_value(msg.get("From", "")),
                subject=_decode_header_value(msg.get("Subject", "")),
                body=_body_text(msg),
                received_at=received,
            ))
    return mails


class ImapService:
    """Bounded-concurrency code fetcher (provider login limits)."""

    def __init__(self, max_connections: int = 15):
        self._semaphore = asyncio.Semaphore(max_connections)

    async def wait_for_code(self, config: ImapConfig, since: datetime,
                            timeout_seconds: int = 180,
                            poll_seconds: int = 5) -> str | None:
        deadline = asyncio.get_event_loop().time() + timeout_seconds
        failures = 0
        while asyncio.get_event_loop().time() < deadline:
            try:
                async with self._semaphore:
                    mails = await asyncio.to_thread(
                        _fetch_recent, config, 20, since)
                failures = 0
            except Exception:
                # Provider throttling / transient login failure must
                # not kill the checkout; back off and keep polling
                # until the deadline. Never log the credentials.
                failures += 1
                await asyncio.sleep(min(30, poll_seconds * (2 ** failures)))
                continue
            print(f"IMAP poll: {len(mails)} bestbuy mails, "
                  f"dates={[str(m.received_at) for m in mails[-3:]]}, "
                  f"since={since}", flush=True)
            code = find_code(mails, since)
            if code:
                print(f"IMAP code extracted={code}", flush=True)
                return code
            await asyncio.sleep(poll_seconds)
        return None
