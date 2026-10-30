# -*- coding: utf-8 -*-
"""Pulse wire backlog checks and deduplicated operational alerts."""
from __future__ import annotations

from datetime import datetime, timezone
from email.mime.text import MIMEText
from email.utils import formataddr
import hashlib
import json
import logging
import os
import smtplib

from . import config, db, wire

log = logging.getLogger(__name__)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def inspect(*, now: datetime | None = None) -> dict:
    """Report old unresolved change events without mutating cursor or outcomes."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cursor = int(db.get_wire_state(wire.CURSOR_KEY, "0") or 0)
    row = db.get_conn().execute(
        """SELECT e.id, e.dev_slug, e.event_type, e.occurred_at,
                  o.status AS outcome_status, o.reason AS outcome_reason,
                  o.attempts AS outcome_attempts
             FROM change_events AS e
             LEFT JOIN wire_event_outcomes AS o ON o.event_id=e.id
            WHERE e.id > ?
              AND (o.event_id IS NULL OR o.status NOT IN ('processed', 'excluded'))
            ORDER BY e.id ASC LIMIT 1""",
        (cursor,),
    ).fetchone()
    backlog = int(db.get_conn().execute(
        """SELECT COUNT(*)
             FROM change_events AS e
             LEFT JOIN wire_event_outcomes AS o ON o.event_id=e.id
            WHERE e.id > ?
              AND (o.event_id IS NULL OR o.status NOT IN ('processed', 'excluded'))""",
        (cursor,),
    ).fetchone()[0])
    latest_event = db.get_latest_change_event() or {}
    latest_wire = db.get_conn().execute(
        "SELECT published_at FROM wire_items ORDER BY published_at DESC, id DESC LIMIT 1",
    ).fetchone()
    oldest = dict(row) if row else None
    oldest_at = _parse_timestamp(oldest.get("occurred_at")) if oldest else None
    oldest_age = ((current - oldest_at).total_seconds() / 3600
                  if oldest_at else None)
    threshold = max(1, int(config.WIRE_HEALTH_ALERT_AFTER_HOURS))
    issues = []
    if not config.WIRE_ENABLED:
        status = "disabled"
    else:
        status = "healthy"
        if oldest and oldest_age is not None and oldest_age > threshold:
            status = "alert"
            issues.append(
                f"Pulse event {oldest['id']} for {oldest.get('dev_slug') or 'unknown development'} "
                f"has been unresolved for {oldest_age:.1f} hours "
                f"(threshold {threshold} hours; backlog {backlog})"
            )

    return {
        "status": status,
        "checked_at": current.isoformat().replace("+00:00", "Z"),
        "cursor": cursor,
        "latest_event_id": int(latest_event.get("id") or 0),
        "backlog_count": backlog,
        "oldest_pending": oldest,
        "oldest_pending_age_hours": round(oldest_age, 2) if oldest_age is not None else None,
        "latest_wire_published_at": latest_wire["published_at"] if latest_wire else None,
        "issues": issues,
    }


def _signature(report: dict) -> str:
    oldest = report.get("oldest_pending") or {}
    stable = {
        "status": report.get("status"),
        "cursor": report.get("cursor"),
        "oldest_event_id": oldest.get("id"),
        "oldest_dev_slug": oldest.get("dev_slug"),
        "outcome_reason": oldest.get("outcome_reason"),
        "email_delivery_enabled": config.WIRE_HEALTH_EMAIL_ENABLED,
    }
    return hashlib.sha256(
        json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _send_alert(report: dict) -> bool:
    recipients = [
        email.strip() for email in config.WIRE_HEALTH_EMAIL_RECIPIENTS.split(",")
        if email.strip()
    ]
    sender = os.getenv("BREVO_SENDER_EMAIL", "").strip()
    smtp_user = os.getenv("BREVO_SMTP_USER", "").strip()
    smtp_pass = os.getenv("BREVO_SMTP_PASS", "")
    if not recipients or not sender or not smtp_user or not smtp_pass:
        log.error("Pulse wire is blocked; alert email is not configured")
        return False

    oldest = report.get("oldest_pending") or {}
    body = "\n".join([
        "Casamigo Pulse wire has an unresolved event backlog.",
        f"Cursor: {report.get('cursor')}",
        f"Latest event: {report.get('latest_event_id')}",
        f"Backlog count: {report.get('backlog_count')}",
        f"Oldest pending event: {oldest.get('id')}",
        f"Development: {oldest.get('dev_slug')}",
        f"Event type: {oldest.get('event_type')}",
        f"Outcome: {oldest.get('outcome_status') or 'unattempted'} / {oldest.get('outcome_reason') or 'none'}",
        f"Age hours: {report.get('oldest_pending_age_hours')}",
        *[f"Issue: {issue}" for issue in report.get("issues") or []],
    ])
    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = "Casamigo Pulse update backlog is stalled"
    message["From"] = formataddr(("Casamigo MCP", sender))
    message["To"] = ", ".join(recipients)
    try:
        with smtplib.SMTP("smtp-relay.brevo.com", 587, timeout=30) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(sender, recipients, message.as_string())
    except Exception as exc:
        log.error("Pulse wire alert email failed (%s)", type(exc).__name__)
        return False
    return True


def check_and_alert(*, now: datetime | None = None) -> dict:
    """Check current backlog, mail once per unchanged blocker, clear when healthy."""
    report = inspect(now=now)
    if report["status"] != "alert":
        if report["status"] == "healthy":
            db.set_wire_state(config.WIRE_HEALTH_ALERT_SIGNATURE_KEY, "")
        return report

    signature = _signature(report)
    previous = db.get_wire_state(config.WIRE_HEALTH_ALERT_SIGNATURE_KEY, "") or ""
    if previous == signature:
        report["alert_delivery"] = "already_sent_for_this_blocker"
        return report

    if config.WIRE_HEALTH_EMAIL_ENABLED:
        if _send_alert(report):
            db.set_wire_state(config.WIRE_HEALTH_ALERT_SIGNATURE_KEY, signature)
            report["alert_delivery"] = "sent"
        else:
            report["alert_delivery"] = "failed"
    else:
        log.error("Pulse wire backlog alert: %s", "; ".join(report["issues"]))
        db.set_wire_state(config.WIRE_HEALTH_ALERT_SIGNATURE_KEY, signature)
        report["alert_delivery"] = "logged_email_disabled"
    return report
