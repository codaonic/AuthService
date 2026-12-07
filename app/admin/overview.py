"""What the Dashboard needs beyond raw counts: how sign-ins compare with the
week before, and a short list of things an admin should look at, each with
where to fix it."""

import time

from sqlalchemy import distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import AdminUser, AuditEvent
from app.email import is_smtp_configured

DAY = 86400

SIGN_IN_EVENTS = ("login_success", "webauthn_login_success")

# token_refused reasons an admin can fix from the console, in words.
REFUSAL_FIXES = {
    "this application isn't allowed this grant_type": (
        "is refused a token type it isn't allowed",
        "If it should keep people signed in, tick “Keep them signed in without repeating login” on its Manage page.",
    ),
}


async def _week(db: AsyncSession, start: float, end: float) -> dict[str, int]:
    in_range = (AuditEvent.ts >= start, AuditEvent.ts < end)
    person = func.coalesce(AuditEvent.data["user_id"].as_string(), AuditEvent.data["email"].as_string())

    async def count(*events: str) -> int:
        return (
            await db.execute(select(func.count()).select_from(AuditEvent).where(*in_range, AuditEvent.event.in_(events)))
        ).scalar_one()

    people = (
        await db.execute(select(func.count(distinct(person))).where(*in_range, AuditEvent.event.in_(SIGN_IN_EVENTS)))
    ).scalar_one()
    return {
        "sign_ins": await count(*SIGN_IN_EVENTS),
        "people": people,
        "sign_ups": await count("signup_success"),
        "failed": await count("login_failure"),
    }


async def pulse(db: AsyncSession) -> dict:
    """Sign-in figures for the last 7 days and the 7 before, to compare."""
    now = time.time()
    return {"current": await _week(db, now - 7 * DAY, now), "previous": await _week(db, now - 14 * DAY, now - 7 * DAY)}


async def attention(db: AsyncSession, admin: AdminUser) -> list[dict]:
    """Most pressing first. Each item: level (danger/warning/info), title,
    detail, and `to`, the console page where it's fixed."""
    items: list[dict] = []
    now = time.time()
    settings = get_settings()

    def add(level: str, title: str, detail: str, to: str | None = None):
        items.append({"level": level, "title": title, "detail": detail, "to": to})

    reuse = (
        await db.execute(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.ts >= now - 7 * DAY, AuditEvent.event == "refresh_token_reuse")
        )
    ).scalar_one()
    if reuse:
        add(
            "danger",
            f"A refresh token was used twice ({reuse}× this week)",
            "That usually means a token was copied. The sign-in it belonged to was ended. Check the Activity log for which app and person.",
            "/admin/audit?q=refresh_token_reuse",
        )

    if admin.must_change_password:
        add("danger", "You're using the default admin password", "Anyone who knows the default can sign in here. Change it now.", "/admin/account")
    if not admin.mfa_secret:
        add(
            "warning",
            "Your admin account has no two-step sign-in",
            "A stolen admin password gives full control of every application. Turn on an authenticator app.",
            "/admin/account",
        )

    client_col = AuditEvent.data["client_id"].as_string()
    reason_col = AuditEvent.data["reason"].as_string()
    refusals = (
        await db.execute(
            select(client_col, reason_col, func.count())
            .where(AuditEvent.ts >= now - DAY, AuditEvent.event == "token_refused")
            .group_by(client_col, reason_col)
            .order_by(func.count().desc())
            .limit(3)
        )
    ).all()
    for client_id, reason, count in refusals:
        what, fix = REFUSAL_FIXES.get(reason or "", ("had token requests refused", f"Reason: {reason or 'see the Activity log'}."))
        add("warning", f"{client_id or 'An application'} {what} ({count}× in 24 h)", fix, "/admin/clients")

    failures = (
        await db.execute(
            select(func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.ts >= now - DAY, AuditEvent.event == "login_failure")
        )
    ).scalar_one()
    if failures >= 20:
        add(
            "warning",
            f"{failures} failed sign-ins in the last 24 hours",
            "Could be someone guessing passwords. Accounts lock after repeated failures; see who in the Activity log.",
            "/admin/audit",
        )

    if not is_smtp_configured():
        add(
            "info",
            "Email isn't set up",
            "Password-reset and verification links can't be emailed, so they wait on this page for you to pass on. Set SMTP_HOST to send them.",
        )
    if not settings.password_breach_check:
        add(
            "info",
            "Leaked passwords are allowed",
            "Set PASSWORD_BREACH_CHECK=true to refuse passwords that appear in known data breaches.",
        )
    return items
