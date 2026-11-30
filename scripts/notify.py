"""
Sends new-posting notifications. Configure via environment variables so no
secrets live in the repo:

    WEBHOOK_URL   - a Discord or Slack incoming-webhook URL. Slack expects a
                    {"text": ...} body and Discord a {"content": ...} body;
                    the right one is picked from the URL.

If WEBHOOK_URL is not set, this just prints to stdout (useful for local
testing / GitHub Actions logs).
"""

import os
import time

import requests

WEBHOOK_URL = os.environ.get("WEBHOOK_URL")
MAX_LISTED = 60          # postings listed per run; the rest are summarized
CHUNK_CHARS = 1800       # Discord caps a message at 2000 chars

TIER_HEADERS = {
    1: "⭐ Internships & apprenticeships",
    2: "🎓 Freshers / early talent (0-1 yrs)",
    3: "💼 Full-time (1-3 yrs)",
}


def _build_lines(postings: list, alerts: list) -> list:
    lines = []
    if postings:
        lines.append(f"**{len(postings)} new matching role(s):**")
        listed = 0
        for tier in (1, 2, 3):
            group = sorted((p for p in postings if p.get("tier", 3) == tier),
                           key=lambda p: (p.get("company", ""), p.get("title", "")))
            if not group or listed >= MAX_LISTED:
                continue
            lines.append(f"\n__{TIER_HEADERS[tier]} ({len(group)})__")
            for p in group:
                if listed >= MAX_LISTED:
                    break
                lines.append(f"• **{p['company']}** — {p['title']} ({p['location']})\n  <{p['url']}>")
                listed += 1
        if len(postings) > listed:
            lines.append(f"\n…and {len(postings) - listed} more.")
        repo = os.environ.get("GITHUB_REPOSITORY")
        if repo:
            server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
            lines.append(f"\n📋 All open roles: <{server}/{repo}/blob/main/data/latest_job_postings.md>")
    if alerts:
        lines.append("\n**Source health:**")
        lines.extend(alerts)
    return lines


def _post(payload: dict):
    for _ in range(4):
        resp = requests.post(WEBHOOK_URL, json=payload, timeout=15)
        if resp.status_code != 429:
            if resp.status_code >= 400:
                print(f"[notify] webhook returned {resp.status_code}: {resp.text[:200]}")
            return
        try:
            wait = float(resp.json().get("retry_after", 2))
        except Exception:
            wait = float(resp.headers.get("Retry-After", 2))
        time.sleep(min(wait, 30))


def send(postings: list, alerts: list = None):
    alerts = alerts or []
    if not postings and not alerts:
        return

    lines = _build_lines(postings, alerts)
    if not WEBHOOK_URL:
        print("\n[notify] WEBHOOK_URL not set - printing instead:\n")
        print("\n".join(lines))
        return

    key = "text" if "hooks.slack.com" in WEBHOOK_URL else "content"
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > CHUNK_CHARS:
            _post({key: chunk})
            chunk = ""
            time.sleep(0.5)
        chunk += line + "\n"
    if chunk:
        _post({key: chunk})
