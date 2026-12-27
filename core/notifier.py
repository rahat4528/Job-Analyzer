"""
Alert Evaluation & Notification Digest Engine
Evaluates active alert subscriptions against newly indexed live jobs,
records unseen matches in SQLite, formats human-readable digests,
and optionally dispatches via SMTP email or Telegram Bot API.
"""

import json
import logging
import os
import smtplib
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from typing import Any, Dict, List, Optional

from core.db import (
    list_alert_subscriptions,
    mark_subscription_notified,
    record_alert_match,
    search_global_jobs,
)

logger = logging.getLogger(__name__)


def build_digest_text(
    subscription: Dict[str, Any],
    matches: List[Dict[str, Any]],
    base_url: str = ""
) -> str:
    """Format a concise digest message for email or Telegram."""
    title = subscription.get("title") or "Job Alert"
    count = len(matches)
    lines = [f"{count} new match(es) for '{title}':", ""]
    for m in matches[:10]:
        deadline_str = m.get("deadline") or "Open"
        if isinstance(deadline_str, str) and "T" in deadline_str:
            deadline_str = deadline_str.split("T")[0]
        sal = m.get("salary") or "Negotiable"
        lines.append(
            f"- {m.get('title')} at {m.get('company')} | {sal} | Deadline: {deadline_str}\n  Apply: {m.get('apply_url')}"
        )
    if count > 10:
        lines.append(f"...and {count - 10} more match(es).")

    token = subscription.get("unsubscribe_token")
    if token:
        unsub_path = f"/api/global/alerts/unsubscribe/{token}"
        unsub_link = f"{base_url.rstrip('/')}{unsub_path}" if base_url else unsub_path
        lines.append("")
        lines.append(f"Unsubscribe: {unsub_link}")

    return "\n".join(lines)


def send_email_digest(to_email: str, subject: str, body: str) -> Dict[str, Any]:
    """Send an email digest via SMTP when configured via environment variables."""
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_port = int(os.environ.get("SMTP_PORT", "587") or 587)
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    smtp_from = os.environ.get("SMTP_FROM", smtp_user or "alerts@job-analyzer.local").strip()

    if not smtp_host or not to_email:
        return {"sent": False, "channel": "email", "reason": "SMTP_HOST not configured"}

    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = smtp_from
        msg["To"] = to_email
        msg.set_content(body)

        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            server.starttls()
            if smtp_user and smtp_pass:
                server.login(smtp_user, smtp_pass)
            server.send_message(msg)
        return {"sent": True, "channel": "email"}
    except Exception as e:
        logger.warning(f"[Notifier] Email dispatch failed: {e}")
        return {"sent": False, "channel": "email", "reason": str(e)}


def send_telegram_digest(chat_id: str, text: str) -> Dict[str, Any]:
    """Send a Telegram Bot notification when TELEGRAM_BOT_TOKEN is configured."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token or not chat_id:
        return {"sent": False, "channel": "telegram", "reason": "TELEGRAM_BOT_TOKEN not configured"}

    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = json.dumps({"chat_id": chat_id, "text": text[:4000]}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return {"sent": True, "channel": "telegram"}
            return {"sent": False, "channel": "telegram", "reason": f"HTTP {resp.status}"}
    except Exception as e:
        logger.warning(f"[Notifier] Telegram dispatch failed: {e}")
        return {"sent": False, "channel": "telegram", "reason": str(e)}


def evaluate_and_notify(
    owner_id: Optional[str] = None,
    send_notifications: bool = True,
    base_url: str = ""
) -> Dict[str, Any]:
    """
    Evaluate active alert subscriptions against live non-sample jobs.
    Records only newly seen matches and sends digests if a channel is configured.
    """
    subs = list_alert_subscriptions(owner_id=owner_id) if owner_id else list_alert_subscriptions(owner_id=None)
    active_subs = [s for s in subs if s.get("is_active")]

    total_new = 0
    digests: List[Dict[str, Any]] = []

    for sub in active_subs:
        sub_owner = sub.get("owner_id", "default")
        country_arg = sub.get("country") if sub.get("country") not in (None, "", "Worldwide") else None
        exp_arg = sub.get("experience_level") if sub.get("experience_level") not in (None, "", "Any") else None

        matched_jobs = search_global_jobs(
            q=sub.get("query") or None,
            country=country_arg,
            workplace_type="Remote" if sub.get("remote_only") else None,
            experience_level=exp_arg,
            candidate_origin="Bangladesh",
            include_sample=False,
            limit=30
        )

        # Optionally restrict to international-accepting jobs
        if sub.get("international_only"):
            matched_jobs = [
                j for j in matched_jobs
                if j.remote_eligibility.accepts_international or j.candidate_eligibility.is_eligible
            ]

        new_matches_for_sub: List[Dict[str, Any]] = []
        for mj in matched_jobs:
            sal_text = mj.salary.raw_text if mj.salary else "Negotiable"
            inserted = record_alert_match(
                job_id=mj.id,
                title=mj.title,
                company=mj.company.name,
                category=mj.category_name,
                score=1.0,
                explanation=f"Matched subscription: {sub.get('title')}",
                salary=sal_text,
                apply_url=mj.apply_url,
                subscription_id=sub.get("id"),
                owner_id=sub_owner
            )
            if inserted:
                new_matches_for_sub.append({
                    "job_id": mj.id,
                    "title": mj.title,
                    "company": mj.company.name,
                    "salary": sal_text,
                    "deadline": mj.deadline.isoformat() if mj.deadline else None,
                    "apply_url": mj.apply_url
                })

        if not new_matches_for_sub:
            continue

        total_new += len(new_matches_for_sub)
        digest_text = build_digest_text(sub, new_matches_for_sub, base_url=base_url)

        channel = (sub.get("notify_channel") or "none").lower()
        target = (sub.get("notify_target") or "").strip()
        delivery = {"sent": False, "channel": channel, "reason": "In-app digest only"}

        if send_notifications and target:
            if channel == "email":
                delivery = send_email_digest(
                    to_email=target,
                    subject=f"[Job-Analyzer] {len(new_matches_for_sub)} new match(es): {sub.get('title')}",
                    body=digest_text
                )
            elif channel == "telegram":
                delivery = send_telegram_digest(chat_id=target, text=digest_text)

        if delivery.get("sent"):
            mark_subscription_notified(sub["id"])

        digests.append({
            "subscription_id": sub["id"],
            "title": sub["title"],
            "new_matches_count": len(new_matches_for_sub),
            "matches": new_matches_for_sub,
            "digest_preview": digest_text,
            "delivery": delivery
        })

    return {
        "subscriptions_evaluated": len(active_subs),
        "new_matches_count": total_new,
        "digests": digests,
        "evaluated_at": datetime.now(timezone.utc).isoformat()
    }
