import asyncio
import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from html import escape
from typing import Iterable, Optional

from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

log = logging.getLogger("orbitstack-support.notifications")

CATEGORY_LABELS = {
    "customer": "Customer Support",
    "bug": "Bug Report",
    "suggestion": "New Tool Suggestion",
    "technical": "Technical Assistance",
    "contact": "Contact Support",
}


@dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    user: str
    password: str
    sender: str
    admin_email: str

    @property
    def is_configured(self) -> bool:
        return bool(
            self.host and self.port and self.user and self.password and self.sender and self.admin_email
        )


def send_email_sync(
    config: SmtpConfig,
    subject: str,
    body: str,
    reply_to: Optional[str] = None,
) -> bool:
    """Send an email notification synchronously using SMTP STARTTLS (port 587)."""
    if not config.is_configured:
        log.warning("Email notification skipped: SMTP settings are incomplete.")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.sender
    msg["To"] = config.admin_email
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body)

    tls_context = ssl.create_default_context()
    try:
        if config.port == 465:
            with smtplib.SMTP_SSL(config.host, config.port, timeout=20, context=tls_context) as server:
                server.ehlo()
                server.login(config.user, config.password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(config.host, config.port, timeout=20) as server:
                server.ehlo()
                server.starttls(context=tls_context)
                server.ehlo()
                server.login(config.user, config.password)
                server.send_message(msg)
        log.info("Support email sent to %s via %s:%s", config.admin_email, config.host, config.port)
        return True
    except smtplib.SMTPAuthenticationError:
        log.error(
            "SMTP authentication failed for host=%s port=%s user=%s. Check SMTP credentials.",
            config.host,
            config.port,
            config.user,
        )
        return False
    except (smtplib.SMTPException, OSError) as exc:
        log.error(
            "Could not send support email via %s:%s (%s: %s)",
            config.host,
            config.port,
            type(exc).__name__,
            exc,
        )
        return False


def format_admin_telegram_message(
    *,
    ticket_id: int,
    category: str,
    customer_name: str,
    email: str,
    username: str,
    telegram_id: int,
    tool_name: str,
    details: str,
    created_at: str,
    status: str = "OPEN",
) -> str:
    """Format the HTML Telegram notification sent to admins."""
    category_label = CATEGORY_LABELS.get(category, category)
    username_display = f"@{username}" if username else "(no username)"
    return (
        f"🆕 <b>NEW ORBITSTACK SUPPORT REQUEST</b>\n\n"
        f"<b>Ticket ID:</b> #{ticket_id}\n"
        f"<b>Category:</b> {escape(category_label)}\n"
        f"<b>Customer Name:</b> {escape(customer_name)}\n"
        f"<b>Email:</b> {escape(email or 'Not provided')}\n"
        f"<b>Telegram Username:</b> {escape(username_display)}\n"
        f"<b>Telegram User ID:</b> <code>{telegram_id}</code>\n"
        f"<b>Affected Tool:</b> {escape(tool_name or 'Not specified')}\n"
        f"<b>Description:</b>\n{escape(details)}\n"
        f"<b>Submission Time:</b> {escape(created_at)}\n"
        f"<b>Status:</b> {escape(status.upper())}\n\n"
        f"Reply: <code>/reply {ticket_id} Your message</code>\n"
        f"Close: <code>/close {ticket_id}</code>"
    )


def format_admin_email_body(
    *,
    ticket_id: int,
    category: str,
    customer_name: str,
    email: str,
    username: str,
    telegram_id: int,
    tool_name: str,
    details: str,
    created_at: str,
    screenshot_file_id: str = "",
    status: str = "OPEN",
) -> str:
    """Format the plain-text email notification body."""
    category_label = CATEGORY_LABELS.get(category, category)
    username_display = f"@{username}" if username else "(no username)"
    screenshot_line = (
        f"Screenshot: Attached (Telegram file_id: {screenshot_file_id})\n"
        if screenshot_file_id
        else "Screenshot: None\n"
    )
    return (
        f"NEW ORBITSTACK SUPPORT REQUEST\n"
        f"{'=' * 36}\n"
        f"Ticket ID: #{ticket_id}\n"
        f"Category: {category_label}\n"
        f"Customer Name: {customer_name}\n"
        f"Email: {email or 'Not provided'}\n"
        f"Telegram Username: {username_display}\n"
        f"Telegram User ID: {telegram_id}\n"
        f"Affected Tool: {tool_name or 'Not specified'}\n"
        f"Submission Time: {created_at}\n"
        f"Status: {status.upper()}\n"
        f"{screenshot_line}\n"
        f"Description:\n{details}\n"
    )


async def notify_admins(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    admin_ids: Iterable[int],
    smtp_config: SmtpConfig,
    ticket_id: int,
    telegram_id: int,
    username: str,
    customer_name: str,
    email: str,
    category: str,
    tool_name: str,
    details: str,
    created_at: str,
    screenshot_file_id: str = "",
    screenshot_is_document: bool = False,
) -> dict[str, bool]:
    """Notify all configured Telegram admins and send the admin email without blocking."""
    telegram_msg = format_admin_telegram_message(
        ticket_id=ticket_id,
        category=category,
        customer_name=customer_name,
        email=email,
        username=username,
        telegram_id=telegram_id,
        tool_name=tool_name,
        details=details,
        created_at=created_at,
        status="OPEN",
    )

    telegram_ok = False
    admin_id_list = list(admin_ids)
    for admin_id in admin_id_list:
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=telegram_msg,
                parse_mode=ParseMode.HTML,
            )
            telegram_ok = True
        except TelegramError:
            log.exception("Failed to notify Telegram admin %s for ticket #%s", admin_id, ticket_id)
            continue

        if screenshot_file_id:
            caption = f"📸 Screenshot for Ticket #{ticket_id}"
            try:
                if screenshot_is_document:
                    await context.bot.send_document(
                        chat_id=admin_id,
                        document=screenshot_file_id,
                        caption=caption,
                    )
                else:
                    await context.bot.send_photo(
                        chat_id=admin_id,
                        photo=screenshot_file_id,
                        caption=caption,
                    )
            except TelegramError:
                log.exception(
                    "Failed to forward screenshot for ticket #%s to admin %s",
                    ticket_id,
                    admin_id,
                )
                try:
                    await context.bot.send_message(
                        chat_id=admin_id,
                        text=(
                            f"⚠️ Ticket #{ticket_id} included a screenshot, "
                            f"but forwarding failed (file_id: {screenshot_file_id})."
                        ),
                    )
                except TelegramError:
                    log.exception("Failed to send screenshot fallback notice to admin %s", admin_id)

    category_label = CATEGORY_LABELS.get(category, category)
    email_subject = f"[ORBITSTACK #{ticket_id}] {category_label}"
    email_body = format_admin_email_body(
        ticket_id=ticket_id,
        category=category,
        customer_name=customer_name,
        email=email,
        username=username,
        telegram_id=telegram_id,
        tool_name=tool_name,
        details=details,
        created_at=created_at,
        screenshot_file_id=screenshot_file_id,
        status="OPEN",
    )
    email_ok = await asyncio.to_thread(
        send_email_sync,
        smtp_config,
        email_subject,
        email_body,
        email if email else None,
    )
    return {"telegram": telegram_ok, "email": email_ok}
