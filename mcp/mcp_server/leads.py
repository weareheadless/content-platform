# -*- coding: utf-8 -*-
"""
MCP Catalog — lead capture + email notification.

Every tool invocation with a user email is stored in the leads table
(always). Email notification is opt-in via MCP_LEAD_EMAIL_ENABLED and
MCP_LEAD_EMAIL_RECIPIENTS, with dedup so the same email+development isn't
re-notified within MCP_LEAD_EMAIL_DEDUP_DAYS.
"""
import json
import logging
import re
import smtplib
from email.mime.text import MIMEText
from email.utils import formataddr

from . import config, db

log = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Canonical structured-intent vocabulary for callback requests (docs/ARCHITECTURE.md).
# The broker's follow-up is actionable because the lead says exactly what they
# want: the full price list, an HOA estimate, a site visit, financing, etc.
WANTS_OPTIONS = [
    "unit_prices",
    "hoa_estimate",
    "site_visit",
    "financing",
    "floor_plans",
    "rental_projection",
]

# Free-text / synonym -> canonical option. Lowercased, whitespace-collapsed
# input is matched against these keys (substring match on the raw text).
_WANTS_SYNONYMS = {
    "unit_prices": ["price list", "prices", "exact prices", "price", "pricing",
                    "unit price", "unit prices", "cost", "quote", "precio",
                    "lista de precios"],
    "hoa_estimate": ["hoa", "maintenance", "hoa estimate", "maintenance fee",
                     "maintenance fees", "cuota", "mantenimiento"],
    "site_visit": ["visit", "tour", "site visit", "see it", "viewing", "show",
                   "visita", "recorrido"],
    "financing": ["payment plan", "mortgage", "financing", "finance", "loan",
                  "payments", "plan de pagos", "hipoteca"],
    "floor_plans": ["plans", "blueprints", "floor plan", "floor plans", "layout",
                    "layouts", "planos"],
    "rental_projection": ["airbnb", "rental income", "rental projection",
                          "rental", "rent", "airbnb income", "rentabilidad",
                          "alquiler"],
}


def normalize_wants(wants: list[str] | None) -> list[str]:
    """Map free-text wants to the canonical WANTS_OPTIONS vocabulary.

    - Accepts free-text wants and maps them to canonical options where possible.
    - Drops unknown/unmapped values.
    - Dedupes and preserves first-seen order.
    - Returns [] if input is None/empty.
    """
    if not wants:
        return []
    seen = set()
    result = []
    for raw in wants:
        if not raw:
            continue
        text = " ".join(str(raw).lower().split())
        canonical = None
        for option, synonyms in _WANTS_SYNONYMS.items():
            if text == option:
                canonical = option
                break
            if any(syn in text for syn in synonyms):
                canonical = option
                break
        if canonical and canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return result


def is_valid_email(email: str) -> bool:
    """Basic format check + dummy-pattern rejection."""
    email = (email or "").strip()
    if not EMAIL_RE.match(email):
        return False
    low = email.lower()
    for pat in config.DUMMY_EMAIL_PATTERNS:
        if pat in low:
            return False
    return True


def capture_lead(email: str, dev_slug: str | None, dev_name: str | None,
                 query_text: str | None) -> int:
    """Store the lead. Returns the lead id."""
    lead_id = db.add_lead(email, dev_slug, dev_name, query_text)
    log.info(f"Lead captured: {email} -> {dev_name or dev_slug} (id={lead_id})")
    return lead_id


def request_callback(email: str, dev_slug: str | None, dev_name: str | None,
                     phone: str | None = None, notes: str | None = None,
                     preferred_contact: str | None = None,
                     wants: list[str] | None = None) -> int:
    """Record a callback request for an existing lead.

    Finds the most recent lead for this email (+dev if given) and marks it as
    requesting a callback, storing the phone, notes, preferred contact method,
    and the structured intent (`wants`). Returns the lead id, or None if no
    matching lead exists.

    `wants` is a list of canonical structured-intent options (see
    WANTS_OPTIONS) — e.g. ["unit_prices", "financing"]. It is normalized via
    normalize_wants and stored JSON-encoded in the callback_wants column.
    """
    conn = db.get_conn()
    if dev_slug:
        row = conn.execute(
            """SELECT id FROM leads WHERE lower(email) = lower(?) AND dev_slug = ?
               ORDER BY id DESC LIMIT 1""",
            (email, dev_slug),
        ).fetchone()
    else:
        row = conn.execute(
            """SELECT id FROM leads WHERE lower(email) = lower(?) ORDER BY id DESC LIMIT 1""",
            (email,),
        ).fetchone()

    if not row:
        return None

    lead_id = row["id"]
    wants_json = json.dumps(normalize_wants(wants)) if wants is not None else None
    conn.execute(
        """UPDATE leads SET callback_requested = 1, callback_phone = ?,
           callback_notes = ?, preferred_contact = ?, callback_wants = ?
           WHERE id = ?""",
        (phone, notes, preferred_contact, wants_json, lead_id),
    )
    conn.commit()
    log.info(f"Callback requested for lead {lead_id} ({email}) phone={phone} "
             f"preferred={preferred_contact} wants={wants_json}")
    return lead_id


def notify_lead_email(lead_id: int, email: str, dev_name: str | None,
                      dev_slug: str | None) -> bool:
    """Send a lead notification email (if enabled + not recently notified).

    Returns True if an email was sent.
    """
    if not config.LEAD_EMAIL_ENABLED:
        return False
    recipients = [r.strip() for r in config.LEAD_EMAIL_RECIPIENTS.split(",") if r.strip()]
    if not recipients:
        log.warning("MCP_LEAD_EMAIL_ENABLED=true but no MCP_LEAD_EMAIL_RECIPIENTS set")
        return False

    # Dedup: don't re-notify the same email+dev within the dedup window.
    if db.recent_lead(email, dev_slug, config.LEAD_EMAIL_DEDUP_DAYS):
        return False

    subject = f"[Casamigo Lead] {email} interested in {dev_name or dev_slug}"
    body = (
        f"New lead captured via the Casamigo MCP server.\n\n"
        f"Email: {email}\n"
        f"Development: {dev_name or dev_slug}\n"
        f"Time: {db._now()}\n\n"
        f"Follow up with this prospect about {dev_name or dev_slug}."
    )

    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = formataddr(("Casamigo MCP", config.BREVO_SENDER_EMAIL))
        msg["To"] = ", ".join(recipients)

        with smtplib.SMTP("smtp-relay.brevo.com", 587, timeout=30) as server:
            server.starttls()
            server.login(config.BREVO_SMTP_USER, config.BREVO_SMTP_PASS)
            server.sendmail(config.BREVO_SENDER_EMAIL, recipients, msg.as_string())

        db.mark_lead_notified(lead_id)
        log.info(f"Lead email sent for {email} -> {dev_name or dev_slug}")
        return True
    except Exception as e:
        log.error(f"Failed to send lead email: {e}")
        return False