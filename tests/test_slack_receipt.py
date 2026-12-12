"""Slack billing mail → forward draft with Stripe receipt + invoice, never sent."""
from __future__ import annotations

import base64
import email
from dataclasses import replace
from datetime import datetime
from email import policy

import pytest

from synbee_bot.receipts import slack_billing as mod
from synbee_bot.receipts.slack_billing import (
    Attachment,
    ReceiptConfig,
    ReceiptError,
    fetch_stripe_pdfs,
    load_receipt_config,
    run_slack_receipts,
    stripe_link,
)

ACCT = "acct_1AF7R4Kn8UsRHK5g"
TOKEN = "live_YWNjdF8xQUY3UjRLbjh-_abc"
HTML = ("<html><head><style>p{}</style></head><body><h1>모두 준비되었습니다!</h1>"
        f'<a href="https://invoice.stripe.com/i/{ACCT}/{TOKEN}?s=ap">영수증 보기</a>'
        "<!--[if mso]><style>p { font-family: Arial }</style><![endif]-->"
        "</body></html>")
SIG = '<div dir="ltr"><b>Dr. Dongsoo Yang</b><div>Associate Professor</div></div>'
AFTER_MS = int(datetime.fromisoformat("2027-01-09T16:32:00+09:00").timestamp() * 1000)
BEFORE_MS = int(datetime.fromisoformat("2026-12-09T16:32:00+09:00").timestamp() * 1000)
CFG = ReceiptConfig(
    enabled=True, query="from:no-reply@slack.com subject:갱신",
    start_after=datetime.fromisoformat("2026-12-10T00:00:00+09:00"),
    drafted_label="영수증초안", checked_label="SlackReceiptChecked",
    to="admin@example.ac.kr", body="선생님께,\n\n첨부와 같이 청구 부탁드립니다.\n\n양동수 드림",
)
PDFS = [Attachment("Receipt-2034-0159-1584.pdf", "application/pdf", b"%PDF-receipt"),
        Attachment("Invoice-SBIE-13624570.pdf", "application/pdf", b"%PDF-invoice")]


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def slack_mail(msg_id="m1", *, html=HTML, internal_ms=AFTER_MS):
    return {
        "id": msg_id, "threadId": f"t{msg_id}", "internalDate": str(internal_ms),
        "payload": {
            "mimeType": "multipart/mixed",
            "headers": [{"name": "From", "value": "Slack <no-reply@slack.com>"},
                        {"name": "To", "value": "pi@example.ac.kr"},
                        {"name": "Subject", "value": "팀 SynBEE Lab의 플랜이 갱신되었습니다."},
                        {"name": "Date", "value": "Sat, 9 Jan 2027 08:32:36 +0000"},
                        {"name": "Message-ID", "value": f"<{msg_id}@slack.com>"}],
            "parts": [
                {"mimeType": "multipart/alternative", "parts": [
                    {"mimeType": "text/plain", "body": {"data": b64(b"plain")}},
                    {"mimeType": "text/html", "body": {"data": b64(html.encode())}},
                ]},
                {"mimeType": "application/pdf", "filename": "slack_invoice_SBIE-1.pdf",
                 "body": {"attachmentId": "A1"}},
            ],
        },
    }


class FakeGmail:
    def __init__(self, mails, *, threads=None):
        self._mails = {m["id"]: m for m in mails}
        self._threads = threads or {}
        self.queries, self.drafts, self.modifications = [], [], []

    def ensure_label(self, name, *, background="", text="", hidden=False):
        return f"L_{name}"

    def search_message_ids(self, query, *, max_results=100):
        self.queries.append(query)
        return list(self._mails)

    def get_full(self, message_id):
        return self._mails[message_id]

    def get_attachment(self, message_id, attachment_id):
        return b"%PDF-slack-original"

    def thread_label_sets(self, thread_id):
        return self._threads.get(thread_id, [("INBOX",)])

    def default_signature_html(self):
        return SIG

    def create_draft(self, raw, *, thread_id):
        self.drafts.append((thread_id, raw))

    def modify(self, message_id, *, add=None, remove=None):
        self.modifications.append((message_id, add or []))


def parse(raw: str):
    return email.message_from_bytes(base64.urlsafe_b64decode(raw), policy=policy.default)


def ok_fetch(acct, token):
    assert (acct, token) == (ACCT, TOKEN)
    return PDFS


# --- link ---------------------------------------------------------------------
def test_stripe_link_survives_html_escaping():
    assert stripe_link(HTML.replace("?s=ap", "?s=ap&amp;x=1")) == (ACCT, TOKEN)
    assert stripe_link("<a href='https://slack.com'>no</a>") is None


# --- happy path -----------------------------------------------------------------
def test_draft_forwards_original_with_receipt_and_invoice_and_marks_unread():
    gmail = FakeGmail([slack_mail()])
    summary = run_slack_receipts(gmail, CFG, fetch=ok_fetch)

    assert len(summary.drafted) == 1 and not summary.failed
    thread_id, raw = gmail.drafts[0]
    assert thread_id == "tm1"
    msg = parse(raw)
    assert msg["To"] == "admin@example.ac.kr"
    assert msg["Subject"] == "Fwd: 팀 SynBEE Lab의 플랜이 갱신되었습니다."
    assert msg["In-Reply-To"] == "<m1@slack.com>"
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert names == ["slack_invoice_SBIE-1.pdf",
                     "Receipt-2034-0159-1584.pdf", "Invoice-SBIE-13624570.pdf"]
    html_part = msg.get_body(("html",)).get_content()
    assert "첨부와 같이 청구 부탁드립니다." in html_part
    assert "Dr. Dongsoo Yang" in html_part
    assert "Forwarded message" in html_part and "영수증 보기" in html_part
    assert "p{}" not in html_part  # <head> styles dropped
    assert "font-family" not in msg.get_body(("plain",)).get_content()
    assert gmail.modifications == [
        ("m1", ["UNREAD", "L_영수증초안", "L_SlackReceiptChecked"])]


def test_query_excludes_checked_mail_and_mail_before_start():
    gmail = FakeGmail([])
    run_slack_receipts(gmail, CFG, fetch=ok_fetch)
    q = gmail.queries[0]
    assert "-label:SlackReceiptChecked" in q
    assert f"after:{int(CFG.start_after.timestamp())}" in q


# --- leave alone ------------------------------------------------------------------
def test_next_month_in_a_thread_with_last_months_forward_is_still_drafted():
    # Slack's monthly mails can share a thread; a SENT forward of December
    # must not hide January.
    gmail = FakeGmail([slack_mail()], threads={"tm1": [("INBOX",), ("SENT",), ("DRAFT",)]})
    summary = run_slack_receipts(gmail, CFG, fetch=ok_fetch)
    assert len(gmail.drafts) == 1 and summary.drafted


def test_inline_images_are_not_attached():
    mail = slack_mail()
    mail["payload"]["parts"].append(
        {"mimeType": "image/png", "filename": "logo.png", "body": {"attachmentId": "A2"},
         "headers": [{"name": "Content-Disposition", "value": "inline; filename=logo.png"},
                     {"name": "Content-ID", "value": "<logo>"}]})
    gmail = FakeGmail([mail])
    run_slack_receipts(gmail, CFG, fetch=ok_fetch)
    names = [a.get_filename() for a in parse(gmail.drafts[0][1]).iter_attachments()]
    assert "logo.png" not in names and len(names) == 3


def test_mail_before_start_after_is_ignored():
    gmail = FakeGmail([slack_mail(internal_ms=BEFORE_MS)])
    summary = run_slack_receipts(gmail, CFG, fetch=ok_fetch)
    assert not gmail.drafts and not gmail.modifications and summary.skipped


def test_dry_run_downloads_but_writes_nothing():
    gmail = FakeGmail([slack_mail()])
    summary = run_slack_receipts(gmail, CFG, fetch=ok_fetch, dry_run=True)
    assert summary.drafted and not gmail.drafts and not gmail.modifications


# --- failures are loud, and never half-drafted --------------------------------------
def test_stripe_failure_leaves_mail_untouched_for_retry():
    def broken(acct, token):
        raise ReceiptError("Stripe download failed: 503")
    gmail = FakeGmail([slack_mail()])
    summary = run_slack_receipts(gmail, CFG, fetch=broken)
    assert summary.failed and not gmail.drafts and not gmail.modifications


def test_stripe_failure_for_days_gives_up_once_and_is_checked(monkeypatch):
    def broken(acct, token):
        raise ReceiptError("Stripe download failed: 503")
    monkeypatch.setattr(mod.time, "time", lambda: AFTER_MS / 1000 + 4 * 24 * 3600)
    gmail = FakeGmail([slack_mail()])
    summary = run_slack_receipts(gmail, CFG, fetch=broken)
    assert summary.failed and "gave up" in summary.failed[0]
    assert gmail.modifications == [("m1", ["L_SlackReceiptChecked"])]


def test_one_crashing_mail_does_not_block_the_next():
    calls = []
    def flaky(acct, token):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return PDFS
    gmail = FakeGmail([slack_mail("m1"), slack_mail("m2")])
    summary = run_slack_receipts(gmail, CFG, fetch=flaky)
    assert len(summary.failed) == 1 and len(gmail.drafts) == 1


def test_stripe_errors_never_log_the_invoice_token():
    import requests
    def get(url, params=None, timeout=None):
        raise requests.ConnectionError(f"failed {url}")
    with pytest.raises(ReceiptError) as err:
        fetch_stripe_pdfs(ACCT, TOKEN, get=get)
    assert TOKEN not in str(err.value) and ACCT not in str(err.value)


def test_mail_without_receipt_link_fails_once_then_is_checked():
    gmail = FakeGmail([slack_mail(html="<body>no button</body>")])
    summary = run_slack_receipts(gmail, CFG, fetch=ok_fetch)
    assert summary.failed and not gmail.drafts
    assert gmail.modifications == [("m1", ["L_SlackReceiptChecked"])]


def test_missing_recipient_or_body_refuses_to_run():
    with pytest.raises(ReceiptError):
        run_slack_receipts(FakeGmail([]), replace(CFG, to=""), fetch=ok_fetch)
    with pytest.raises(ReceiptError):
        run_slack_receipts(FakeGmail([]), replace(CFG, body=""), fetch=ok_fetch)


# --- Stripe client ------------------------------------------------------------------
class Resp:
    def __init__(self, status=200, *, json_data=None, content=b"", headers=None):
        self.status_code, self._json = status, json_data
        self.content, self.headers = content, headers or {}

    def json(self):
        return self._json


def test_fetch_stripe_pdfs_returns_receipt_then_invoice_with_stripe_names():
    def get(url, params=None, timeout=None):
        if "receipt_file_url" in url:
            return Resp(json_data={"file_url": "https://dash/receipt"})
        if "pdf_file_url" in url:
            return Resp(json_data={"file_url": "https://s3/inv"})
        name = "Receipt-1.pdf" if "receipt" in url else "Invoice-2.pdf"
        return Resp(content=b"%PDF-1.4",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})
    got = fetch_stripe_pdfs(ACCT, TOKEN, get=get)
    assert [a.filename for a in got] == ["Receipt-1.pdf", "Invoice-2.pdf"]


def test_fetch_stripe_pdfs_rejects_non_pdf(monkeypatch):
    def get(url, params=None, timeout=None):
        if "file_url" in url:
            return Resp(json_data={"file_url": "https://x/file"})
        return Resp(content=b"<html>login</html>")
    with pytest.raises(ReceiptError):
        fetch_stripe_pdfs(ACCT, TOKEN, get=get)


# --- config -----------------------------------------------------------------------
def test_repo_config_loads_and_takes_recipient_from_env_only():
    cfg = load_receipt_config(env={"SLACK_RECEIPT_TO": "a@b.c",
                                   "SLACK_RECEIPT_BODY": "x\r\ny"})
    assert cfg.enabled and "no-reply@slack.com" in cfg.query
    assert cfg.to == "a@b.c" and cfg.body == "x\ny"
    text = mod.DEFAULT_CONFIG.read_text(encoding="utf-8")
    assert "@korea.ac.kr" not in text.split("slack_receipt:")[1]


def test_preview_drafts_to_self_and_touches_no_labels():
    gmail = FakeGmail([slack_mail(internal_ms=BEFORE_MS)],
                      threads={"tm1": [("SENT",)]})
    mod.preview_draft(gmail, CFG, "m1", fetch=ok_fetch)
    msg = parse(gmail.drafts[0][1])
    assert msg["To"] == "pi@example.ac.kr"
    assert "admin@example.ac.kr" in msg.get_body(("plain",)).get_content()
    assert len(list(msg.iter_attachments())) == 3
    assert not gmail.modifications
