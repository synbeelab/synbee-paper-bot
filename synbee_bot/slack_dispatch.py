"""Slack Block Kit message builder + dispatcher."""
from __future__ import annotations

import datetime as dt
import sys
from typing import Iterable

from .models import Paper, Verdict


MISSION_NAMES = {
    1: "🧬 Mission 1 — 천연물·효소",
    2: "⚙️ Mission 2 — Genome/RNA tools",
    3: "💊 Mission 3 — Probiotic/Microbiome",
    None: "🔬 General",
}


def _truncate(s: str, n: int) -> str:
    if not s:
        return ""
    return s if len(s) <= n else s[: n - 1] + "…"


def build_paper_blocks(paper: Paper, verdict: Verdict) -> list[dict]:
    """Return a Block Kit block array for one paper."""
    mission_label = MISSION_NAMES.get(verdict.mission, "🔬 General")
    score_emoji = "⭐" * min(5, max(1, (verdict.score + 1) // 2))

    title_block = {
        "type": "header",
        "text": {"type": "plain_text",
                 "text": _truncate(paper.title, 145), "emoji": True},
    }

    meta = f"*{paper.journal}* · {paper.year or ''} · {paper.authors_short(3)}"
    meta_block = {
        "type": "context",
        "elements": [{"type": "mrkdwn", "text": meta}],
    }

    score_block = {
        "type": "section",
        "text": {"type": "mrkdwn",
                 "text": f"{mission_label}  {score_emoji} *score {verdict.score}/10*"},
    }

    summary_lines: list[str] = []
    if verdict.one_liner:
        summary_lines.append(f"🇰🇷 _{verdict.one_liner}_")
    if verdict.one_liner_en:
        summary_lines.append(f"🇬🇧 _{verdict.one_liner_en}_")
    summary_block = None
    if summary_lines:
        summary_block = {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "\n".join(summary_lines)},
        }

    abstract_block = None
    if paper.abstract:
        abstract_block = {
            "type": "section",
            "text": {"type": "mrkdwn",
                     "text": "*Abstract*\n> " + _truncate(paper.abstract.replace("\n", " "), 600)},
        }

    actions = {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "text": {"type": "plain_text", "text": "📄 논문 열기"},
                "url": paper.url,
                "action_id": f"open_{paper.id}",
            },
        ],
    }
    if paper.doi:
        actions["elements"].append({
            "type": "button",
            "text": {"type": "plain_text", "text": "🔗 DOI"},
            "url": f"https://doi.org/{paper.doi}",
            "action_id": f"doi_{paper.id}",
        })

    blocks = [title_block, meta_block, score_block]
    if summary_block:
        blocks.append(summary_block)
    if abstract_block:
        blocks.append(abstract_block)
    blocks.append(actions)
    blocks.append({"type": "divider"})
    return blocks


def build_summary_blocks(stats: dict, title: str = "🐝 SynBEE 논문 알림") -> list[dict]:
    """Top-of-digest summary."""
    lines = [
        f"*{title} — {stats.get('date', 'today')}*",
        (
            f"수집 {stats.get('collected', 0)}편 → "
            f"중복 제거 후 {stats.get('new', 0)}편 → "
            f"LLM 통과 {stats.get('passed', 0)}편 → "
            f"푸시 {stats.get('posted', 0)}편"
        ),
    ]
    failed = stats.get("failed", 0)
    if failed:
        lines.append(f"⚠️ Slack 전송 실패 {failed}편 (stderr 확인)")
    return [
        {"type": "section",
         "text": {"type": "mrkdwn", "text": "\n".join(lines)}},
        {"type": "divider"},
    ]


SLACK_SECTION_LIMIT = 3000


def _streak_note(last_success: dt.date | None, today: dt.date) -> str:
    """How long this source has been down, when that is worth saying.

    A multi-day outage used to post a byte-identical alert every morning, so
    the reader could not tell a fresh blip from one entering its third day —
    and the number that actually matters, how much of the MAX_SINCE_DAYS
    recovery window is left before preprints start being dropped outright, was
    nowhere in the message.
    """
    if last_success is None:
        return ""
    days = (today - last_success).days
    if days < 2:  # one missed day is a blip, not a streak
        return ""
    return f" ({days}일째 연속 실패, 마지막 정상 수집 {last_success.isoformat()})"


def build_source_alert_blocks(failures: dict[str, str], date: str,
                              last_success: dict[str, dt.date | None] | None = None,
                              today: dt.date | None = None) -> list[dict]:
    """Warning for sources that could not be collected.

    A dead source makes for a digest that looks perfectly normal and is quietly
    incomplete — and on a day when nothing passes the filter, there is no digest
    at all to attach the warning to. So this goes out as its own message.

    `last_success` is each failed source's watermark, which is already the
    record of when it last delivered; passing it turns a repeated alert into a
    legible streak. Omitting it keeps the old single-day wording.

    Reasons are budgeted to fit Slack's 3000-character section limit. Fetch
    errors carry full URLs and several sources can fail at once; an oversized
    section is rejected outright, which would drop the one message saying the
    digest is incomplete.
    """
    header = f"🚨 *논문 수집 실패* — {date}\n"
    footer = ("\n\n_실패한 소스의 논문은 '대체 수집'으로 표시된 것만 오늘 판정에 포함됐습니다. "
              "해당 소스의 수집 기준일은 전진하지 않으므로, 다음 런이 빠진 기간을 다시 훑습니다._")

    items = sorted(failures.items())
    today = today or dt.date.today()
    watermarks = last_success or {}
    prefixes = {name: f"• *{name}*{_streak_note(watermarks.get(name), today)} — "
                for name, _ in items}

    budget = SLACK_SECTION_LIMIT - len(header) - len(footer)
    overhead = sum(len(p) + 1 for p in prefixes.values())  # +1 for the newline
    # Keep a floor so every source stays named even when reasons are enormous.
    per_reason = max(60, (budget - overhead) // max(1, len(items)))
    detail = "\n".join(f"{prefixes[name]}{_truncate(reason, per_reason)}"
                       for name, reason in items)

    text = header + detail + footer
    if len(text) > SLACK_SECTION_LIMIT:  # pathological source count — clamp hard
        text = text[: SLACK_SECTION_LIMIT - 1] + "…"
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "divider"},
    ]


def post_source_alert(token: str, channel: str, failures: dict[str, str],
                      date: str,
                      last_success: dict[str, dt.date | None] | None = None) -> bool:
    """Announce failed sources. Returns True if the alert reached Slack."""
    if not failures:
        return False
    try:
        client = make_slack_client(token)
        client.chat_postMessage(
            channel=channel,
            blocks=build_source_alert_blocks(failures, date, last_success),
            text=f"논문 수집 실패: {', '.join(sorted(failures))}",
        )
        return True
    except Exception as e:
        sys.stderr.write(f"source alert post failed: {e}\n")
        return False


def post_paper(client, channel: str, paper: Paper, verdict: Verdict) -> dict:
    blocks = build_paper_blocks(paper, verdict)
    fallback = f"{paper.title} ({paper.journal})"
    return client.chat_postMessage(
        channel=channel, blocks=blocks, text=fallback,
        unfurl_links=False, unfurl_media=False,
    )


def post_summary(client, channel: str, stats: dict, title: str = "🐝 SynBEE 논문 알림") -> dict:
    blocks = build_summary_blocks(stats, title=title)
    return client.chat_postMessage(
        channel=channel, blocks=blocks,
        text=f"SynBEE digest: {stats.get('posted', 0)} papers",
    )


def make_slack_client(token: str):
    try:
        from slack_sdk import WebClient
    except ImportError:
        sys.stderr.write("slack_sdk not installed.\n")
        raise
    client = WebClient(token=token)
    # chat.postMessage is rate-limited at roughly 1 msg/sec per channel. Now that
    # the per-run post cap is gone, a busy day or a backfill can exceed that, and
    # a 429 would otherwise surface as a failed post — i.e. a dropped paper.
    try:
        from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
        client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=5))
    except Exception as e:  # older slack_sdk — degrade, don't crash
        sys.stderr.write(f"(rate-limit retry handler unavailable: {e})\n")
    return client


# One section block holds 3000 characters; stay under it so a long run of
# summaries never silently truncates a paper out of the list.
BRIEF_CHARS = 2700
# The separator is also how the caller counts papers back out of a built
# message, so splitting on it must recover exactly the lines put in.
BRIEF_SEP = "\n\n"


def build_brief_blocks(items: list[tuple[Paper, Verdict]],
                       heading: str) -> list[list[dict]]:
    """Group the lower tier into compact list messages, one line per paper.

    A full card per paper costs about a third of a screen, so the digest's
    length — not its relevance — is what makes it unreadable once the filter
    widens. These papers still arrive in full (title, journal, score, the
    Korean one-liner and a link); they just cost a line instead of a card.

    Returns one block list per Slack message, each under the block and
    character limits, so the caller can attribute a failed message to exactly
    the papers it carried.
    """
    lines: list[str] = []
    for paper, verdict in items:
        title = _truncate(paper.title, 180).replace("<", "&lt;").replace(">", "&gt;")
        link = f"<{paper.url}|{title}>" if paper.url else title
        head = f"*{verdict.score}* · {link} · _{paper.journal}_"
        # `one_liner` is the judgment trace — it ends in "미션 N에 해당합니다", which
        # is the bot's reason for passing the paper, not information about the
        # paper. On a list of fifty entries that reason is noise; what the reader
        # needs is what the work contributed, which is what `one_liner_en` holds.
        # Fall back to the Korean line so an empty field never lists a paper bare.
        summary = verdict.one_liner_en or verdict.one_liner
        lines.append(head + ("\n" + summary if summary else ""))

    chunks: list[list[str]] = []
    cur: list[str] = []
    size = 0
    for line in lines:
        if cur and size + len(line) + 2 > BRIEF_CHARS:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(line)
        size += len(line) + 2
    if cur:
        chunks.append(cur)

    out: list[list[dict]] = []
    for i, chunk in enumerate(chunks):
        label = heading if i == 0 else f"{heading} ({i + 1})"
        out.append([
            {"type": "context", "elements": [{"type": "mrkdwn", "text": label}]},
            {"type": "section",
             "text": {"type": "mrkdwn", "text": BRIEF_SEP.join(chunk)}},
            {"type": "divider"},
        ])
    return out


def post_papers(token: str, channel: str, items: Iterable[tuple[Paper, Verdict]],
                summary: dict | None = None, title: str = "🐝 SynBEE 논문 알림",
                card_min_score: int | None = None,
                ) -> tuple[int, list[tuple[Paper, Verdict]]]:
    """Post per-paper messages, then a final digest summary reflecting the
    actual success/failure counts.

    `card_min_score` splits delivery by score: papers at or above it get a full
    card, the rest arrive as a compact list. None keeps every paper on a card.
    The split is presentation only — nothing is dropped, and a paper that fails
    to post comes back in `failed_items` either way.

    Returns (posted_count, failed_items). The caller needs the actual failed
    items, not just a count, so it can avoid marking them seen — a paper marked
    seen is never evaluated again, so a failed post would silently lose it.
    """
    client = make_slack_client(token)
    items_list = list(items)
    posted = 0
    failed_items: list[tuple[Paper, Verdict]] = []

    if card_min_score is None:
        cards, briefs = items_list, []
    else:
        cards = [iv for iv in items_list if iv[1].score >= card_min_score]
        briefs = [iv for iv in items_list if iv[1].score < card_min_score]

    for paper, verdict in cards:
        try:
            post_paper(client, channel, paper, verdict)
            posted += 1
        except Exception as e:
            failed_items.append((paper, verdict))
            sys.stderr.write(f"  ! post failed for {paper.id}: {e}\n")

    if briefs:
        # Chunk and message must agree, or a failed post would be attributed to
        # the wrong papers and the right ones would be marked seen unsent.
        start = 0
        heading = f"📋 참고 — score {card_min_score - 1} 이하 {len(briefs)}편"
        for blocks in build_brief_blocks(briefs, heading):
            n = len(blocks[1]["text"]["text"].split(BRIEF_SEP))
            carried = briefs[start:start + n]
            start += n
            try:
                client.chat_postMessage(
                    channel=channel, blocks=blocks,
                    text=f"참고 논문 {len(carried)}편")
                posted += len(carried)
            except Exception as e:
                failed_items.extend(carried)
                sys.stderr.write(f"  ! brief post failed ({len(carried)} papers): {e}\n")
    if summary is not None:
        final = dict(summary)
        final["posted"] = posted
        final["failed"] = len(failed_items)
        try:
            post_summary(client, channel, final, title=title)
        except Exception as e:
            sys.stderr.write(f"summary post failed: {e}\n")
    return posted, failed_items
