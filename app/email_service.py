"""Reusable email delivery service for demo booking confirmations, reminders, reschedules, and cancellations."""
from __future__ import annotations

import html
import logging
import os
import smtplib
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

log = logging.getLogger("metamate.email")

# In-memory dev/test outbox (stores sanitized metadata + rendered text/html without exposing raw tokens in logs).
_DEV_OUTBOX: list[dict] = []


class EmailDeliveryError(RuntimeError):
    pass


@dataclass(frozen=True)
class EmailResult:
    provider: str
    recipient: str
    subject: str


def dev_outbox() -> list[dict]:
    """Return recent dev-mode email records (for local verification and automated tests)."""
    return list(_DEV_OUTBOX)


def clear_dev_outbox() -> None:
    _DEV_OUTBOX.clear()


def _provider() -> str:
    mode = (os.getenv("EMAIL_PROVIDER") or "auto").strip().lower()
    if mode == "auto":
        return "smtp" if (os.getenv("SMTP_HOST") or "").strip() else "console"
    return mode


def _frontend_base() -> str:
    return (os.getenv("FRONTEND_URL") or "http://localhost:3000").strip().rstrip("/")


def _format_local_datetime(dt: datetime, tz_name: str) -> tuple[str, str]:
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    local = dt.astimezone(tz)
    return local.strftime("%A, %B %d, %Y"), local.strftime("%I:%M %p")


def _send_email_sync(*, to_email: str, subject: str, text_body: str, html_body: str, kind: str, booking_ref: str) -> EmailResult:
    provider = _provider()
    from_email = (os.getenv("SMTP_FROM_EMAIL") or "noreply@metamate.local").strip()
    from_name = (os.getenv("SMTP_FROM_NAME") or "MetaMate").strip()

    if provider == "disabled":
        raise EmailDeliveryError("Email delivery is disabled by configuration")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{from_email}>"
    msg["To"] = to_email
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    if provider == "console":
        _DEV_OUTBOX.append({
            "kind": kind,
            "booking_ref": booking_ref,
            "to": to_email,
            "subject": subject,
            "text_body": text_body,
            "html_body": html_body,
        })
        if len(_DEV_OUTBOX) > 100:
            del _DEV_OUTBOX[:-100]
        # Never log raw access tokens in server logs.
        log.info("dev_email_recorded kind=%s booking_ref=%s to=%s subject=%s", kind, booking_ref, to_email, subject)
        return EmailResult(provider="console", recipient=to_email, subject=subject)

    if provider != "smtp":
        raise EmailDeliveryError(f"Unsupported EMAIL_PROVIDER: {provider}")

    host = (os.getenv("SMTP_HOST") or "").strip()
    if not host:
        raise EmailDeliveryError("SMTP_HOST is not configured")
    port = int((os.getenv("SMTP_PORT") or "587").strip() or "587")
    username = (os.getenv("SMTP_USERNAME") or "").strip()
    password = os.getenv("SMTP_PASSWORD") or ""
    use_ssl = (os.getenv("SMTP_USE_SSL") or "false").strip().lower() in {"1", "true", "yes"}
    use_tls = (os.getenv("SMTP_USE_TLS") or "true").strip().lower() in {"1", "true", "yes"}
    timeout = float((os.getenv("SMTP_TIMEOUT_SECONDS") or "10").strip() or "10")

    if from_email.lower().endswith(".local"):
        log.warning(
            "smtp_unverified_local_sender from_email=%s host=%s — relays like Brevo require a verified SMTP_FROM_EMAIL domain/address for inbox delivery",
            from_email,
            host,
        )

    try:
        refused: dict = {}
        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=timeout) as smtp:
                if username:
                    smtp.login(username, password)
                refused = smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as smtp:
                smtp.ehlo()
                if use_tls:
                    smtp.starttls()
                    smtp.ehlo()
                if username:
                    smtp.login(username, password)
                refused = smtp.send_message(msg)
        if refused:
            raise EmailDeliveryError(f"SMTP server refused recipient(s): {list(refused.keys())}")
        log.info("smtp_email_sent kind=%s booking_ref=%s from=%s to=%s", kind, booking_ref, from_email, to_email)
        return EmailResult(provider="smtp", recipient=to_email, subject=subject)
    except Exception as exc:
        log.warning("smtp_email_failed kind=%s booking_ref=%s to=%s error=%s", kind, booking_ref, to_email, exc)
        raise EmailDeliveryError(f"SMTP send failed: {exc}") from exc


def _render_card_email(
    *,
    heading: str,
    intro: str,
    customer_name: str,
    product_name: str,
    booking_ref: str,
    date_label: str,
    time_label: str,
    timezone_label: str,
    duration_minutes: int,
    join_url: str | None = None,
    reschedule_url: str | None = None,
    cancel_url: str | None = None,
    schedule_url: str | None = None,
    cta_label: str = "JOIN YOUR DEMO",
    footer_note: str = "No account, registration, or login is required — just click the button above to enter your live demo.",
) -> tuple[str, str]:
    text_lines = [
        f"Hi {customer_name},",
        "",
        intro,
        "",
        f"Booking Reference: {booking_ref}",
        f"Product: {product_name}",
        f"Date: {date_label}",
        f"Time: {time_label} ({timezone_label})",
        f"Duration: {duration_minutes} minutes",
        "",
    ]
    if join_url:
        text_lines.append(f"{cta_label}: {join_url}")
    if reschedule_url:
        text_lines.append(f"Reschedule: {reschedule_url}")
    if cancel_url:
        text_lines.append(f"Cancel Booking: {cancel_url}")
    if schedule_url:
        text_lines.append(f"Schedule a New Demo: {schedule_url}")
    text_lines.extend(["", footer_note, "", "— MetaMate"])

    e = html.escape
    cta_html = ""
    if join_url:
        cta_html = (
            f'<div style="margin:24px 0;text-align:center;">'
            f'<a href="{e(join_url)}" style="display:inline-block;background:#6d28d9;color:#ffffff;'
            f'text-decoration:none;font-weight:700;font-size:15px;padding:14px 28px;border-radius:12px;">'
            f'{e(cta_label)}</a></div>'
        )
    elif schedule_url:
        cta_html = (
            f'<div style="margin:24px 0;text-align:center;">'
            f'<a href="{e(schedule_url)}" style="display:inline-block;background:#6d28d9;color:#ffffff;'
            f'text-decoration:none;font-weight:700;font-size:15px;padding:14px 28px;border-radius:12px;">'
            f'SCHEDULE A NEW DEMO</a></div>'
        )

    manage_links = []
    if reschedule_url:
        manage_links.append(f'<a href="{e(reschedule_url)}" style="color:#6d28d9;text-decoration:underline;">Reschedule demo</a>')
    if cancel_url:
        manage_links.append(f'<a href="{e(cancel_url)}" style="color:#b91c1c;text-decoration:underline;">Cancel booking</a>')
    manage_html = (
        f'<p style="margin:16px 0 0;font-size:13px;color:#52525b;text-align:center;">{" &nbsp;|&nbsp; ".join(manage_links)}</p>'
        if manage_links
        else ""
    )

    html_body = f"""<!DOCTYPE html>
<html lang="en">
<body style="margin:0;padding:24px;background:#f4f4f5;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#18181b;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #e4e4e7;">
    <div style="background:linear-gradient(135deg,#4c1d95,#4338ca);padding:24px 28px;color:#ffffff;">
      <p style="margin:0;font-size:12px;letter-spacing:0.12em;text-transform:uppercase;color:#ddd6fe;">MetaMate Live Product Demo</p>
      <h1 style="margin:6px 0 0;font-size:22px;line-height:1.25;">{e(heading)}</h1>
    </div>
    <div style="padding:28px;">
      <p style="margin:0 0 12px;font-size:15px;">Hi {e(customer_name)},</p>
      <p style="margin:0 0 20px;font-size:15px;line-height:1.5;color:#3f3f46;">{e(intro)}</p>
      <table style="width:100%;border-collapse:collapse;background:#fafafa;border:1px solid #e4e4e7;border-radius:12px;font-size:14px;">
        <tr><td style="padding:10px 14px;color:#71717a;width:40%;">Booking Reference</td><td style="padding:10px 14px;font-weight:700;">{e(booking_ref)}</td></tr>
        <tr><td style="padding:10px 14px;color:#71717a;border-top:1px solid #e4e4e7;">Product</td><td style="padding:10px 14px;border-top:1px solid #e4e4e7;font-weight:600;">{e(product_name)}</td></tr>
        <tr><td style="padding:10px 14px;color:#71717a;border-top:1px solid #e4e4e7;">Date</td><td style="padding:10px 14px;border-top:1px solid #e4e4e7;">{e(date_label)}</td></tr>
        <tr><td style="padding:10px 14px;color:#71717a;border-top:1px solid #e4e4e7;">Time</td><td style="padding:10px 14px;border-top:1px solid #e4e4e7;">{e(time_label)} ({e(timezone_label)})</td></tr>
        <tr><td style="padding:10px 14px;color:#71717a;border-top:1px solid #e4e4e7;">Duration</td><td style="padding:10px 14px;border-top:1px solid #e4e4e7;">{duration_minutes} minutes</td></tr>
      </table>
      {cta_html}
      <p style="margin:0;font-size:13px;line-height:1.5;color:#52525b;text-align:center;">{e(footer_note)}</p>
      {manage_html}
    </div>
  </div>
</body>
</html>"""
    return "\n".join(text_lines), html_body


def send_booking_confirmation(
    *,
    to_email: str,
    customer_name: str,
    product_name: str,
    booking_ref: str,
    scheduled_start_at: datetime,
    customer_timezone: str,
    duration_minutes: int,
    raw_token: str,
    rescheduled: bool = False,
) -> EmailResult:
    base = _frontend_base()
    join_url = f"{base}/demo/join/{raw_token}"
    reschedule_url = f"{base}/demo/reschedule/{raw_token}"
    cancel_url = f"{base}/demo/cancel/{raw_token}"
    date_label, time_label = _format_local_datetime(scheduled_start_at, customer_timezone)
    subject = (
        "Your MetaMate Product Demo Has Been Rescheduled"
        if rescheduled
        else "Your MetaMate Product Demo Is Confirmed!"
    )
    heading = "Your Demo Is Rescheduled" if rescheduled else "Your Demo Is Confirmed"
    intro = (
        f"Your live MetaMate walkthrough of {product_name} has been updated to the new time below."
        if rescheduled
        else f"Thank you for booking a live MetaMate product walkthrough of {product_name}."
    )
    text_body, html_body = _render_card_email(
        heading=heading,
        intro=intro,
        customer_name=customer_name,
        product_name=product_name,
        booking_ref=booking_ref,
        date_label=date_label,
        time_label=time_label,
        timezone_label=customer_timezone,
        duration_minutes=duration_minutes,
        join_url=join_url,
        reschedule_url=reschedule_url,
        cancel_url=cancel_url,
        cta_label="JOIN YOUR DEMO",
    )
    return _send_email_sync(
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        kind="rescheduled" if rescheduled else "confirmation",
        booking_ref=booking_ref,
    )


def send_booking_reminder(
    *,
    to_email: str,
    customer_name: str,
    product_name: str,
    booking_ref: str,
    scheduled_start_at: datetime,
    customer_timezone: str,
    duration_minutes: int,
    raw_token: str,
    window_label: str,
) -> EmailResult:
    base = _frontend_base()
    join_url = f"{base}/demo/join/{raw_token}"
    reschedule_url = f"{base}/demo/reschedule/{raw_token}"
    cancel_url = f"{base}/demo/cancel/{raw_token}"
    date_label, time_label = _format_local_datetime(scheduled_start_at, customer_timezone)
    subject = f"Reminder: Your MetaMate Demo Starts in {window_label}"
    intro = f"Friendly reminder that your live MetaMate product demo of {product_name} begins in {window_label}."
    text_body, html_body = _render_card_email(
        heading=f"Demo Starting in {window_label}",
        intro=intro,
        customer_name=customer_name,
        product_name=product_name,
        booking_ref=booking_ref,
        date_label=date_label,
        time_label=time_label,
        timezone_label=customer_timezone,
        duration_minutes=duration_minutes,
        join_url=join_url,
        reschedule_url=reschedule_url,
        cancel_url=cancel_url,
        cta_label="JOIN YOUR DEMO",
    )
    return _send_email_sync(
        to_email=to_email,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
        kind=f"reminder_{window_label.replace(' ', '_')}",
        booking_ref=booking_ref,
    )


def send_booking_cancellation(
    *,
    to_email: str,
    customer_name: str,
    product_name: str,
    booking_ref: str,
    scheduled_start_at: datetime,
    customer_timezone: str,
    duration_minutes: int,
    reason: str = "",
) -> EmailResult:
    base = _frontend_base()
    schedule_url = f"{base}/schedule"
    date_label, time_label = _format_local_datetime(scheduled_start_at, customer_timezone)
    intro = f"Your scheduled MetaMate product demo of {product_name} has been cancelled."
    if reason:
        intro += f" Reason: {reason}"
    text_body, html_body = _render_card_email(
        heading="Demo Booking Cancelled",
        intro=intro,
        customer_name=customer_name,
        product_name=product_name,
        booking_ref=booking_ref,
        date_label=date_label,
        time_label=time_label,
        timezone_label=customer_timezone,
        duration_minutes=duration_minutes,
        schedule_url=schedule_url,
        footer_note="The previous demo access link has been deactivated. You can schedule another time whenever you're ready without creating an account.",
    )
    return _send_email_sync(
        to_email=to_email,
        subject="Your MetaMate Product Demo Has Been Cancelled",
        text_body=text_body,
        html_body=html_body,
        kind="cancellation",
        booking_ref=booking_ref,
    )
