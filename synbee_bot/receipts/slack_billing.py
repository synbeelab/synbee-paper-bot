"""Slack billing mail → forward draft with the Stripe receipt and invoice.

Each month Slack mails a "플랜이 갱신되었습니다" notice whose '영수증 보기'
button opens a Stripe hosted-invoice page. He used to open it, download the
receipt and the invoice, and forward the Slack mail with both PDFs to the
grant administrator. This stage does the same up to the send button:

1. find new Slack billing mail (config `slack_receipt.query`),
2. read the Stripe link from its HTML and ask Stripe for both PDF files —
   the hosted page is a JS app, but the two download buttons call public
   `invoicedata.stripe.com/*_file_url/<acct>/<token>` endpoints,
3. save a forward draft (original attachment + receipt + invoice) in the
   original thread, then mark the original UNREAD + labelled so he reviews
   and sends it himself.

Nothing is ever sent. The recipient and the note text are read from the
environment (`SLACK_RECEIPT_TO`, `SLACK_RECEIPT_BODY`) because this repo is
public and both name a person and a grant.
"""
from __future__ import annotations

import base64
import html
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import parseaddr
from pathlib import Path
from typing import Any

import requests
import yaml

from synbee_bot.spam_rescue.gmail import GmailClient, GmailError

DEFAULT_CONFIG = (Path(__file__).resolve().parent.parent.parent
                  / "config" / "spam_rescue.yml")

STRIPE_LINK = re.compile(
    r"https://invoice\.stripe\.com/i/(acct_[A-Za-z0-9]+)/(live_[A-Za-z0-9_-]+)")
STRIPE_DATA = "https://invoicedata.stripe.com"
# (endpoint, fallback filename) — order is the attachment order in the draft.
STRIPE_FILES = (
    ("invoice_receipt_file_url", "Receipt.pdf"),
    ("invoice_pdf_file_url", "Invoice.pdf"),
)
_FETCH_ATTEMPTS = 3
# Stripe failures are retried hourly for this long, then given up once (red run).
GIVE_UP_AFTER_S = 3 * 24 * 3600


class ReceiptError(RuntimeError):
    """A billing mail that should have produced a draft but could not."""


@dataclass(frozen=True)
class Attachment:
    filename: str
    mime_type: str
    data: bytes


@dataclass(frozen=True)
class ReceiptConfig:
    enabled: bool
    query: str
    start_after: datetime
    drafted_label: str
    checked_label: str
    to: str
    body: str


def load_receipt_config(path: Path | None = None,
                        env: dict[str, str] | None = None) -> ReceiptConfig:
    raw = yaml.safe_load((path or DEFAULT_CONFIG).read_text(encoding="utf-8")) or {}
    sec = raw.get("slack_receipt") or {}
    env = env if env is not None else {}
    start = datetime.fromisoformat(str(sec.get("start_after")))
    if start.tzinfo is None:
        raise ValueError("slack_receipt.start_after needs a UTC offset")
    return ReceiptConfig(
        enabled=bool(sec.get("enabled", False)),
        query=str(sec.get("query", "")),
        start_after=start,
        drafted_label=str(sec.get("drafted_label", "영수증초안")),
        checked_label=str(sec.get("checked_label", "SlackReceiptChecked")),
        to=env.get("SLACK_RECEIPT_TO", "").strip(),
        body=env.get("SLACK_RECEIPT_BODY", "").replace("\r\n", "\n").strip(),
    )


# ---------------------------------------------------------------------------
# MIME reading
# ---------------------------------------------------------------------------
def _b64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _walk(part: dict[str, Any]):
    yield part
    for child in part.get("parts") or []:
        yield from _walk(child)


def html_body(payload: dict[str, Any]) -> str:
    for part in _walk(payload):
        data = (part.get("body") or {}).get("data")
        if part.get("mimeType") == "text/html" and data and not part.get("filename"):
            return _b64(data).decode("utf-8", errors="replace")
    return ""


def headers_of(payload: dict[str, Any]) -> dict[str, str]:
    return {h["name"]: h.get("value", "") for h in payload.get("headers", [])}


def original_attachments(client: GmailClient, message_id: str,
                         payload: dict[str, Any]) -> list[Attachment]:
    found = []
    for part in _walk(payload):
        name = part.get("filename")
        if not name:
            continue
        part_headers = {h["name"].lower(): h.get("value", "")
                        for h in part.get("headers", [])}
        if part_headers.get("content-disposition", "").lower().startswith("inline") \
                and part_headers.get("content-id"):
            continue  # an image the HTML shows via cid:, not a file
        body = part.get("body") or {}
        if body.get("attachmentId"):
            data = client.get_attachment(message_id, body["attachmentId"])
        else:
            data = _b64(body.get("data", ""))
        found.append(Attachment(name, part.get("mimeType") or
                                "application/octet-stream", data))
    return found


def stripe_link(html_text: str) -> tuple[str, str] | None:
    m = STRIPE_LINK.search(html.unescape(html_text))
    return (m.group(1), m.group(2)) if m else None


# ---------------------------------------------------------------------------
# Stripe
# ---------------------------------------------------------------------------
def _filename(resp: requests.Response, url: str, fallback: str) -> str:
    cd = resp.headers.get("Content-Disposition", "")
    m = re.search(r'filename="([^"]+)"', cd) or re.search(
        r'filename%3D%22([^%"]+)%22', url)
    name = m.group(1) if m else fallback
    return re.sub(r"[^\w.\-]", "_", name)


def fetch_stripe_pdfs(acct: str, token: str, *,
                      get: Callable[..., requests.Response] = requests.get
                      ) -> list[Attachment]:
    """Receipt and invoice PDFs for one hosted invoice. Raises on anything
    short of two real PDFs — a half-filled draft is worse than none."""
    out = []
    for endpoint, fallback in STRIPE_FILES:
        last = ""
        for _ in range(_FETCH_ATTEMPTS):
            try:
                meta = get(f"{STRIPE_DATA}/{endpoint}/{acct}/{token}",
                           params={"s": "ap"}, timeout=30)
                if meta.status_code != 200:
                    last = f"{endpoint} → {meta.status_code}"
                    continue
                url = meta.json().get("file_url", "")
                if not url:
                    last = f"{endpoint} returned no file_url"
                    continue
                pdf = get(url, timeout=60)
                if pdf.status_code == 200 and pdf.content[:5] == b"%PDF-":
                    out.append(Attachment(_filename(pdf, url, fallback),
                                          "application/pdf", pdf.content))
                    break
                last = f"{endpoint} file → {pdf.status_code}, not a PDF"
            except (requests.RequestException, ValueError) as exc:
                # Never the message: it carries the URL, i.e. the invoice token,
                # and these logs are public.
                last = f"{endpoint} → {type(exc).__name__}"
        else:
            raise ReceiptError(f"Stripe download failed: {last}")
    return out


# ---------------------------------------------------------------------------
# Draft
# ---------------------------------------------------------------------------
def _one_line(value: str) -> str:
    return re.sub(r"[\r\n]+", " ", value).strip()


def _decoded(value: str) -> str:
    try:
        return _one_line(str(make_header(decode_header(value))))
    except (ValueError, LookupError):
        return _one_line(value)


def _html_to_text(fragment: str) -> str:
    # Comments too: Slack's mail hides an Outlook <style> inside <!--[if mso]>.
    fragment = re.sub(r"<!--.*?-->|<(style|script)[^>]*>.*?</\1>", "", fragment,
                      flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"(?i)<br\s*/?>|</div>|</p>|</tr>", "\n", fragment)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", "", text))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _inner_body(doc: str) -> str:
    m = re.search(r"(?is)<body[^>]*>(.*)</body>", doc)
    return m.group(1) if m else doc


def build_forward_mime(*, headers: dict[str, str], original_html: str,
                       attachments: list[Attachment], to: str, note: str,
                       signature_html: str) -> str:
    """base64url RFC 822 forward, Gmail-style quote block, files attached."""
    subject = _decoded(headers.get("Subject", ""))
    if not re.match(r"(?i)^fwd?:", subject):
        subject = f"Fwd: {subject}"
    fwd_fields = [("보낸사람", headers.get("From", "")),
                  ("Date", headers.get("Date", "")),
                  ("Subject", headers.get("Subject", "")),
                  ("To", headers.get("To", ""))]

    mime = EmailMessage()
    mime["To"] = to
    mime["Subject"] = subject
    original_id = _one_line(headers.get("Message-ID") or headers.get("Message-Id", ""))
    if original_id:
        mime["In-Reply-To"] = original_id
        mime["References"] = original_id

    sig_text = _html_to_text(signature_html) if signature_html else ""
    quote_text = "\n".join(f"{k}: {_decoded(v)}" for k, v in fwd_fields)
    plain = (f"{note}\n\n" + (f"{sig_text}\n\n" if sig_text else "")
             + "---------- Forwarded message ---------\n" + quote_text + "\n\n"
             + _html_to_text(_inner_body(original_html)) + "\n")

    note_html = "".join(f"<div>{html.escape(line)}</div>" if line else "<div><br></div>"
                        for line in note.split("\n"))
    sig_html = ("<div><br></div><div dir=\"ltr\" class=\"gmail_signature\" "
                f"data-smartmail=\"gmail_signature\">{signature_html}</div>"
                if signature_html else "")
    attr = "<br>".join(f"{k}: {html.escape(_decoded(v))}" for k, v in fwd_fields)
    body_html = (
        f"<div dir=\"ltr\">{note_html}{sig_html}</div><br>"
        "<div class=\"gmail_quote\"><div dir=\"ltr\" class=\"gmail_attr\">"
        f"---------- Forwarded message ---------<br>{attr}<br></div><br><br>"
        f"{_inner_body(original_html)}</div>"
    )
    mime.set_content(plain)
    mime.add_alternative(body_html, subtype="html")
    for att in attachments:
        maintype, _, subtype = att.mime_type.partition("/")
        mime.add_attachment(att.data, maintype=maintype or "application",
                            subtype=subtype or "octet-stream", filename=att.filename)
    return base64.urlsafe_b64encode(mime.as_bytes()).decode("ascii")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------
@dataclass
class ReceiptSummary:
    scanned: int = 0
    drafted: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _log(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _signature(client: GmailClient) -> str:
    try:
        return client.default_signature_html().strip()
    except GmailError as exc:
        _log(f"[receipt] could not read Gmail signature ({exc}); drafting without it")
        return ""


def _handle(client: GmailClient, cfg: ReceiptConfig, msg_id: str, *,
            checked_id: str, drafted_id: str, signature: str,
            fetch: Callable[[str, str], list[Attachment]],
            dry_run: bool) -> tuple[str, str]:
    """('drafted'|'skipped', note). Raises on failure.

    The only "done" marker is the checked label, stamped right after the draft.
    Thread history is deliberately not consulted: Slack's monthly mails can
    share a thread, and a SENT forward of last month would then hide this one.
    Logs carry message ids and counts only — the run log is public.
    """
    full = client.get_full(msg_id)
    payload = full.get("payload") or {}
    headers = headers_of(payload)
    received = int(full.get("internalDate", 0)) / 1000
    if received < cfg.start_after.timestamp():
        return "skipped", "before start_after"

    page = html_body(payload)
    link = stripe_link(page)
    if not link:
        # Matched the billing query but carries no receipt button — not
        # retryable. Mark it checked so it fails the run once (GitHub mails
        # him) instead of turning every hourly run red.
        if not dry_run:
            client.modify(msg_id, add=[checked_id])
        raise ReceiptError("no Stripe '영수증 보기' link in the mail")
    try:
        stripe_files = fetch(*link)
    except ReceiptError:
        if not dry_run and time.time() - received > GIVE_UP_AFTER_S:
            # Days of failures: stop retrying hourly, fail this run once.
            client.modify(msg_id, add=[checked_id])
            raise ReceiptError("Stripe still failing after 3 days — gave up; "
                               "forward this one by hand") from None
        raise
    files = original_attachments(client, msg_id, payload) + stripe_files
    if dry_run:
        return "drafted", f"would attach {len(files)} files"

    raw = build_forward_mime(headers=headers, original_html=page, attachments=files,
                             to=cfg.to, note=cfg.body, signature_html=signature)
    client.create_draft(raw, thread_id=full.get("threadId", ""))
    client.modify(msg_id, add=["UNREAD", drafted_id, checked_id])
    return "drafted", f"attached {len(files)} files"


def preview_draft(client: GmailClient, cfg: ReceiptConfig, msg_id: str, *,
                  fetch: Callable[[str, str], list[Attachment]] | None = None) -> str:
    """End-to-end check on one real mail: the same draft, but addressed to
    himself and with no labels touched. Ignores start_after and history."""
    fetch = fetch or (lambda acct, token: fetch_stripe_pdfs(acct, token))
    full = client.get_full(msg_id)
    payload = full.get("payload") or {}
    page = html_body(payload)
    link = stripe_link(page)
    if not link:
        raise ReceiptError("no Stripe '영수증 보기' link in the mail")
    files = original_attachments(client, msg_id, payload) + fetch(*link)
    headers = headers_of(payload)
    me = parseaddr(headers.get("To", ""))[1]
    if not me:
        raise ReceiptError("could not read the mail's recipient for the preview")
    raw = build_forward_mime(headers=headers, original_html=page,
                             attachments=files, to=me,
                             note=f"[미리보기 — 실제 수신자: {cfg.to}]\n\n{cfg.body}",
                             signature_html=_signature(client))
    client.create_draft(raw, thread_id=full.get("threadId", ""))
    _log(f"[receipt:preview] draft to self saved — {len(files)} files attached")
    return ", ".join(a.filename for a in files)


def run_slack_receipts(client: GmailClient, cfg: ReceiptConfig, *,
                       dry_run: bool = False,
                       fetch: Callable[[str, str], list[Attachment]] | None = None
                       ) -> ReceiptSummary:
    if not (cfg.to and cfg.body):
        raise ReceiptError("SLACK_RECEIPT_TO and SLACK_RECEIPT_BODY must both be set")
    fetch = fetch or (lambda acct, token: fetch_stripe_pdfs(acct, token))
    checked_id = client.ensure_label(cfg.checked_label, hidden=True)
    drafted_id = client.ensure_label(cfg.drafted_label)
    after = int(cfg.start_after.timestamp())
    ids = client.search_message_ids(
        f"({cfg.query}) after:{after} -label:{cfg.checked_label}", max_results=20)
    summary = ReceiptSummary(scanned=len(ids))
    signature = _signature(client) if ids and not dry_run else ""
    for msg_id in ids:
        try:
            outcome, note = _handle(client, cfg, msg_id, checked_id=checked_id,
                                    drafted_id=drafted_id, signature=signature,
                                    fetch=fetch, dry_run=dry_run)
        except (ReceiptError, GmailError) as exc:
            # Left unchecked (unless given up), so the next run retries it.
            summary.failed.append(f"{msg_id}: {exc}")
            _log(f"[receipt] FAILED {msg_id}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 — one bad mail must not block the rest
            summary.failed.append(f"{msg_id}: {type(exc).__name__}")
            _log(f"[receipt] FAILED {msg_id}: unexpected {type(exc).__name__}")
            continue
        (summary.drafted if outcome == "drafted" else summary.skipped).append(note)
        _log(f"[receipt{':dry-run' if dry_run else ''}] {outcome.upper()} {msg_id}: {note}")
    _log(f"[receipt] scanned {summary.scanned}, drafted {len(summary.drafted)}, "
         f"skipped {len(summary.skipped)}, failed {len(summary.failed)}")
    return summary
