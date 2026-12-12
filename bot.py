import asyncio
import logging
import os
import re
import signal
import uuid
import warnings
from functools import wraps
from html import escape
from typing import Any, Optional

from dotenv import load_dotenv
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

from database import (
    DatabaseError,
    create_ticket,
    get_recent_tickets,
    get_stats,
    get_ticket,
    init_db,
    update_admin_reply,
    update_ticket_status,
)
from notifications import CATEGORY_LABELS, SmtpConfig, notify_admins

load_dotenv()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=os.getenv("LOG_LEVEL", "INFO"),
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("orbitstack-support")

# Inline nav buttons inside a per_chat/per_user conversation intentionally use per_message=False
# and validate the exact step name embedded in callback_data.
warnings.filterwarnings(
    "ignore",
    message=r".*per_message=False.*CallbackQueryHandler.*",
    category=PTBUserWarning,
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "").strip()
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587") or "587")
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", SMTP_USER).strip()
DATABASE_PATH = os.getenv("DATABASE_PATH", "support.db")
WEBSITE_URL = os.getenv("WEBSITE_URL", "https://tools.orbitstack.in").strip()

BTN_CUSTOMER = "🧑‍💻 Customer Support"
BTN_BUG = "🐞 Report a Bug"
BTN_SUGGEST = "💡 Suggest a New Tool"
BTN_TECHNICAL = "🛠 Technical Assistance"
BTN_CONTACT = "✉️ Contact Support"
BTN_WEBSITE = "🌐 Open ORBITSTACK Tools"

MENU = [
    [KeyboardButton(BTN_CUSTOMER), KeyboardButton(BTN_BUG)],
    [KeyboardButton(BTN_SUGGEST), KeyboardButton(BTN_TECHNICAL)],
    [KeyboardButton(BTN_CONTACT), KeyboardButton(BTN_WEBSITE)],
]
HOME = ReplyKeyboardMarkup(MENU, resize_keyboard=True, is_persistent=True)

CATEGORY_ROUTES = {
    BTN_CUSTOMER: "customer",
    BTN_BUG: "bug",
    BTN_SUGGEST: "suggestion",
    BTN_TECHNICAL: "technical",
    BTN_CONTACT: "contact",
}

CATEGORY_MENU_REGEX = "^(" + "|".join(re.escape(k) for k in CATEGORY_ROUTES) + ")$"
WEBSITE_BUTTON_REGEX = f"^{re.escape(BTN_WEBSITE)}$"

NAME, EMAIL, TOOL, DETAILS, EXPECTED_ACTUAL, SCREENSHOT = range(6)

STATE_NAMES = {
    NAME: "NAME",
    EMAIL: "EMAIL",
    TOOL: "TOOL",
    DETAILS: "DETAILS",
    EXPECTED_ACTUAL: "EXPECTED_ACTUAL",
    SCREENSHOT: "SCREENSHOT",
}

EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def get_smtp_config() -> SmtpConfig:
    return SmtpConfig(
        host=SMTP_HOST,
        port=SMTP_PORT,
        user=SMTP_USER,
        password=SMTP_PASSWORD,
        sender=SMTP_FROM or SMTP_USER,
        admin_email=ADMIN_EMAIL,
    )


def get_website_url() -> str:
    base = WEBSITE_URL or "https://tools.orbitstack.in"
    return base if base.endswith("/") else f"{base}/"


def _draft_key(update: Update) -> str:
    return str(update.effective_chat.id) if update.effective_chat else "default"


def get_draft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> dict[str, Any]:
    drafts = context.user_data.setdefault("drafts", {})
    key = _draft_key(update)
    return drafts.setdefault(key, {})


def reset_draft(
    update: Update, context: ContextTypes.DEFAULT_TYPE, category: str
) -> dict[str, Any]:
    drafts = context.user_data.setdefault("drafts", {})
    key = _draft_key(update)
    draft = {
        "category": category,
        "request_token": str(uuid.uuid4()),
        "submitted": False,
    }
    drafts[key] = draft
    return draft


def clear_draft(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    drafts = context.user_data.get("drafts")
    if isinstance(drafts, dict):
        drafts.pop(_draft_key(update), None)


def is_admin(user_id: Optional[int]) -> bool:
    return bool(user_id is not None and user_id in ADMIN_IDS)


def admin_only(fn):
    @wraps(fn)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_user or not is_admin(update.effective_user.id):
            if update.effective_message:
                await update.effective_message.reply_text(
                    "⛔ This command is for support admins only."
                )
            return None
        return await fn(update, context)

    return wrapper


def build_nav_keyboard(
    state: int, *, include_back: bool = True, include_skip: bool = False
) -> InlineKeyboardMarkup:
    state_name = STATE_NAMES[state]
    row: list[InlineKeyboardButton] = []
    if include_back:
        row.append(
            InlineKeyboardButton("⬅️ Back", callback_data=f"nav:back:{state_name}")
        )
    if include_skip:
        row.append(
            InlineKeyboardButton("⏭️ Skip", callback_data=f"nav:skip:{state_name}")
        )
    row.append(InlineKeyboardButton("❌ Cancel", callback_data="nav:cancel"))
    return InlineKeyboardMarkup([row])


def log_transition(
    update: Update, category: str, from_state: Optional[int], to_state: int
) -> None:
    user_id = update.effective_user.id if update.effective_user else "unknown"
    chat_id = update.effective_chat.id if update.effective_chat else "unknown"
    from_label = STATE_NAMES.get(from_state, "START") if from_state is not None else "START"
    to_label = "END" if to_state == ConversationHandler.END else STATE_NAMES.get(to_state, str(to_state))
    log.info(
        "State transition: user=%s chat=%s category=%s %s -> %s",
        user_id,
        chat_id,
        category,
        from_label,
        to_label,
    )


async def send_step_prompt(
    message_target: Any,
    category: str,
    state: int,
) -> int:
    """Send the prompt and navigation buttons for the given category and state."""
    category_label = CATEGORY_LABELS.get(category, "Support")

    if state == NAME:
        text = (
            f"<b>{escape(category_label)}</b>\n\n"
            "What name should our support team use?"
        )
        markup = build_nav_keyboard(NAME, include_back=False)
    elif state == EMAIL:
        text = (
            "Please enter your email address so we can follow up "
            "(or tap <b>Skip</b> / type <code>skip</code>)."
        )
        markup = build_nav_keyboard(EMAIL, include_back=True, include_skip=True)
    elif state == TOOL:
        tool_prompts = {
            "bug": "Which ORBITSTACK tool or page is affected? (You can type 'Not sure'.)",
            "suggestion": "What is the proposed tool name?",
            "technical": "Which ORBITSTACK tool is this technical issue about?",
        }
        text = tool_prompts.get(
            category, "Which ORBITSTACK tool or page is this about?"
        )
        markup = build_nav_keyboard(TOOL, include_back=True)
    elif state == DETAILS:
        detail_prompts = {
            "customer": "How can we help you today? Please enter your question or issue.",
            "bug": "What happened? Please describe the bug.",
            "suggestion": "What should this new tool do, and what problem would it solve?",
            "technical": "Please describe the technical issue in detail (including what you have already tried).",
            "contact": "Please enter your message for our support team.",
        }
        text = detail_prompts.get(
            category, "Please describe how we can help. Include any useful details."
        )
        markup = build_nav_keyboard(DETAILS, include_back=True)
    elif state == EXPECTED_ACTUAL:
        text = "What did you expect to happen vs. what actually happened?"
        markup = build_nav_keyboard(EXPECTED_ACTUAL, include_back=True)
    elif state == SCREENSHOT:
        text = (
            "You can now send a screenshot/photo of the issue, "
            "or tap <b>Skip</b> / type <code>skip</code>."
        )
        markup = build_nav_keyboard(SCREENSHOT, include_back=True, include_skip=True)
    else:
        return ConversationHandler.END

    await message_target.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    return state


def get_previous_state(category: str, current_state: int) -> Optional[int]:
    if current_state == EMAIL:
        return NAME
    if current_state == TOOL:
        return EMAIL
    if current_state == DETAILS:
        if category in ("bug", "suggestion", "technical"):
            return TOOL
        return EMAIL
    if current_state == EXPECTED_ACTUAL:
        return DETAILS
    if current_state == SCREENSHOT:
        return EXPECTED_ACTUAL
    return None


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id if update.effective_user else "unknown"
    clear_draft(update, context)
    log.info("User %s sent /start (conversation cleared)", user_id)
    await update.effective_message.reply_text(
        "🚀 <b>Welcome to ORBITSTACK Support!</b>\n\n"
        "Your official help desk for ORBITSTACK Tools.\n"
        "Choose an option below and we'll guide you through it.\n\n"
        "We collect only the details needed to handle your request.",
        parse_mode=ParseMode.HTML,
        reply_markup=HOME,
    )
    return ConversationHandler.END


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id if update.effective_user else "unknown"
    clear_draft(update, context)
    log.info("User %s returned to main menu via /menu", user_id)
    await update.effective_message.reply_text(
        "🏠 <b>Main Menu</b>\n\nPlease choose one of the support options below.",
        parse_mode=ParseMode.HTML,
        reply_markup=HOME,
    )
    return ConversationHandler.END


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "ℹ️ <b>ORBITSTACK Support Help</b>\n\n"
        "<b>Menu Options:</b>\n"
        "• 🧑‍💻 <b>Customer Support</b> — General questions and account help\n"
        "• 🐞 <b>Report a Bug</b> — Report an issue (with optional screenshot)\n"
        "• 💡 <b>Suggest a New Tool</b> — Propose a new ORBITSTACK tool\n"
        "• 🛠 <b>Technical Assistance</b> — Troubleshooting and technical help\n"
        "• ✉️ <b>Contact Support</b> — Send a direct message to our team\n"
        "• 🌐 <b>Open ORBITSTACK Tools</b> — Open https://tools.orbitstack.in/\n\n"
        "<b>Commands:</b>\n"
        "/start — Restart the bot and show welcome message\n"
        "/menu — Return to the main menu\n"
        "/cancel — Cancel your current request\n"
        "/help — Show this help guide\n"
        "/website — Open ORBITSTACK Tools",
        parse_mode=ParseMode.HTML,
        reply_markup=HOME,
    )


async def website(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id if update.effective_user else "unknown"
    log.info("Menu selection: user=%s selected Open ORBITSTACK Tools", user_id)
    keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🌐 Open ORBITSTACK Tools", url=get_website_url())]]
    )
    await update.effective_message.reply_text(
        "Open the ORBITSTACK Tools website:",
        reply_markup=keyboard,
    )


def make_website_in_conversation(current_state: int):
    async def _handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        await website(update, context)
        await update.effective_message.reply_text(
            "Your active support request is still in progress. Please continue above or tap Cancel.",
            reply_markup=HOME,
        )
        return current_state

    return _handler


async def begin(
    update: Update, context: ContextTypes.DEFAULT_TYPE, category: str
) -> int:
    user_id = update.effective_user.id if update.effective_user else "unknown"
    reset_draft(update, context, category)
    log.info("Conversation started: user=%s category=%s", user_id, category)
    log_transition(update, category, None, NAME)
    return await send_step_prompt(update.effective_message, category, NAME)


async def menu_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.effective_message.text if update.effective_message else ""
    category = CATEGORY_ROUTES.get(text)
    if not category:
        await update.effective_message.reply_text(
            "Please choose one of the menu buttons, or send /start.",
            reply_markup=HOME,
        )
        return ConversationHandler.END
    user_id = update.effective_user.id if update.effective_user else "unknown"
    log.info("Menu selection: user=%s button=%r -> category=%s", user_id, text, category)
    return await begin(update, context, category)


async def support_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await begin(update, context, "contact")


async def customer_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await begin(update, context, "customer")


async def bug_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await begin(update, context, "bug")


async def suggest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await begin(update, context, "suggestion")


async def technical_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    return await begin(update, context, "technical")


async def get_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category:
        await update.effective_message.reply_text(
            "Your session expired. Please choose an option from the menu.",
            reply_markup=HOME,
        )
        return ConversationHandler.END

    name = (update.effective_message.text or "").strip()
    if len(name) < 2 or len(name) > 100:
        await update.effective_message.reply_text(
            "Please enter a name between 2 and 100 characters.",
            reply_markup=build_nav_keyboard(NAME, include_back=False),
        )
        return NAME

    draft["name"] = name
    log_transition(update, category, NAME, EMAIL)
    return await send_step_prompt(update.effective_message, category, EMAIL)


async def advance_from_email(
    message_target: Any,
    update: Update,
    draft: dict[str, Any],
) -> int:
    category = draft["category"]
    if category in ("bug", "technical", "suggestion"):
        log_transition(update, category, EMAIL, TOOL)
        return await send_step_prompt(message_target, category, TOOL)
    log_transition(update, category, EMAIL, DETAILS)
    return await send_step_prompt(message_target, category, DETAILS)


async def get_email(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category:
        await update.effective_message.reply_text(
            "Your session expired. Please choose an option from the menu.",
            reply_markup=HOME,
        )
        return ConversationHandler.END

    value = (update.effective_message.text or "").strip()
    if value.lower() == "skip":
        draft["email"] = ""
    elif EMAIL_REGEX.fullmatch(value):
        draft["email"] = value
    else:
        await update.effective_message.reply_text(
            "That email doesn't look valid. Please enter a valid email, or tap Skip / type <code>skip</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=build_nav_keyboard(EMAIL, include_back=True, include_skip=True),
        )
        return EMAIL

    return await advance_from_email(update.effective_message, update, draft)


async def get_tool(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category:
        await update.effective_message.reply_text(
            "Your session expired. Please choose an option from the menu.",
            reply_markup=HOME,
        )
        return ConversationHandler.END

    tool = (update.effective_message.text or "").strip()
    if len(tool) < 2 or len(tool) > 150:
        await update.effective_message.reply_text(
            "Please enter a tool or page name between 2 and 150 characters.",
            reply_markup=build_nav_keyboard(TOOL, include_back=True),
        )
        return TOOL

    draft["tool"] = tool
    log_transition(update, category, TOOL, DETAILS)
    return await send_step_prompt(update.effective_message, category, DETAILS)


async def get_details(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category:
        await update.effective_message.reply_text(
            "Your session expired. Please choose an option from the menu.",
            reply_markup=HOME,
        )
        return ConversationHandler.END

    details = (update.effective_message.text or "").strip()
    if len(details) < 5:
        await update.effective_message.reply_text(
            "Please add a little more detail (at least 5 characters).",
            reply_markup=build_nav_keyboard(DETAILS, include_back=True),
        )
        return DETAILS
    if len(details) > 4000:
        await update.effective_message.reply_text(
            "Please keep the description under 4,000 characters.",
            reply_markup=build_nav_keyboard(DETAILS, include_back=True),
        )
        return DETAILS

    draft["details"] = details
    if category == "bug":
        log_transition(update, category, DETAILS, EXPECTED_ACTUAL)
        return await send_step_prompt(
            update.effective_message, category, EXPECTED_ACTUAL
        )

    return await save_request(update, context)


async def get_expected_actual(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> int:
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category:
        await update.effective_message.reply_text(
            "Your session expired. Please choose an option from the menu.",
            reply_markup=HOME,
        )
        return ConversationHandler.END

    expected_actual = (update.effective_message.text or "").strip()
    if len(expected_actual) < 5:
        await update.effective_message.reply_text(
            "Please describe expected vs. actual behavior (at least 5 characters).",
            reply_markup=build_nav_keyboard(EXPECTED_ACTUAL, include_back=True),
        )
        return EXPECTED_ACTUAL
    if len(expected_actual) > 4000:
        await update.effective_message.reply_text(
            "Please keep this response under 4,000 characters.",
            reply_markup=build_nav_keyboard(EXPECTED_ACTUAL, include_back=True),
        )
        return EXPECTED_ACTUAL

    draft["expected_actual"] = expected_actual
    log_transition(update, category, EXPECTED_ACTUAL, SCREENSHOT)
    return await send_step_prompt(update.effective_message, category, SCREENSHOT)


async def get_screenshot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category:
        await update.effective_message.reply_text(
            "Your session expired. Please choose an option from the menu.",
            reply_markup=HOME,
        )
        return ConversationHandler.END

    msg = update.effective_message
    if msg.photo:
        try:
            photo = msg.photo[-1]
            draft["screenshot_file_id"] = photo.file_id
            draft["screenshot_is_document"] = False
        except (IndexError, AttributeError):
            log.exception("Failed to read uploaded photo metadata")
            await msg.reply_text(
                "Could not read that screenshot. Please try sending the photo again, or tap Skip.",
                reply_markup=build_nav_keyboard(SCREENSHOT, include_back=True, include_skip=True),
            )
            return SCREENSHOT
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        draft["screenshot_file_id"] = msg.document.file_id
        draft["screenshot_is_document"] = True
    elif msg.text and msg.text.strip().lower() == "skip":
        draft["screenshot_file_id"] = ""
        draft["screenshot_is_document"] = False
    else:
        await msg.reply_text(
            "Please send a screenshot/photo, or tap <b>Skip</b> / type <code>skip</code>.",
            parse_mode=ParseMode.HTML,
            reply_markup=build_nav_keyboard(SCREENSHOT, include_back=True, include_skip=True),
        )
        return SCREENSHOT

    return await save_request(update, context)


def build_final_details(draft: dict[str, Any]) -> str:
    details = draft.get("details", "").strip()
    if draft.get("category") == "bug" and draft.get("expected_actual"):
        return (
            f"What happened:\n{details}\n\n"
            f"Expected vs. Actual:\n{draft['expected_actual'].strip()}"
        )
    return details


async def save_request(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user = update.effective_user
    draft = get_draft(update, context)
    category = draft.get("category")
    if not category or draft.get("submitted"):
        await update.effective_message.reply_text(
            "This request has already been processed or expired. Choose an option below to start a new request.",
            reply_markup=HOME,
        )
        clear_draft(update, context)
        return ConversationHandler.END

    draft["submitted"] = True
    customer_name = draft.get("name") or (user.full_name if user else "Customer")
    email = draft.get("email", "")
    tool_name = draft.get("tool", "")
    full_details = build_final_details(draft)
    screenshot_file_id = draft.get("screenshot_file_id", "")
    screenshot_is_document = bool(draft.get("screenshot_is_document", False))
    request_token = draft.get("request_token")

    try:
        ticket_id, created, created_at = create_ticket(
            DATABASE_PATH,
            telegram_id=user.id if user else 0,
            username=(user.username or "") if user else "",
            full_name=customer_name,
            email=email,
            category=category,
            tool_name=tool_name,
            details=full_details,
            screenshot_file_id=screenshot_file_id,
            request_token=request_token,
        )
    except DatabaseError:
        draft["submitted"] = False
        await update.effective_message.reply_text(
            "⚠️ We encountered a temporary system issue saving your request. Please try again in a moment.",
            reply_markup=HOME,
        )
        clear_draft(update, context)
        return ConversationHandler.END

    if not created:
        await update.effective_message.reply_text(
            f"ℹ️ Your request was already received as <b>Ticket #{ticket_id}</b>.",
            parse_mode=ParseMode.HTML,
            reply_markup=HOME,
        )
        clear_draft(update, context)
        return ConversationHandler.END

    await notify_admins(
        context,
        admin_ids=ADMIN_IDS,
        smtp_config=get_smtp_config(),
        ticket_id=ticket_id,
        telegram_id=user.id if user else 0,
        username=(user.username or "") if user else "",
        customer_name=customer_name,
        email=email,
        category=category,
        tool_name=tool_name,
        details=full_details,
        created_at=created_at,
        screenshot_file_id=screenshot_file_id,
        screenshot_is_document=screenshot_is_document,
    )

    safe_name = escape(customer_name)
    await update.effective_message.reply_text(
        f"✅ Thank you, {safe_name}!\n\n"
        f"Your request has been submitted successfully.\n"
        f"<b>Ticket ID:</b> #{ticket_id}\n"
        "Our support team will review it and get back to you.",
        parse_mode=ParseMode.HTML,
        reply_markup=HOME,
    )
    log_transition(
        update,
        category,
        SCREENSHOT if category == "bug" else DETAILS,
        ConversationHandler.END,
    )
    clear_draft(update, context)
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    user_id = update.effective_user.id if update.effective_user else "unknown"
    clear_draft(update, context)
    log.info("User %s cancelled active conversation via /cancel", user_id)
    await update.effective_message.reply_text(
        "❌ Request cancelled. You can choose another option below.",
        reply_markup=HOME,
    )
    return ConversationHandler.END


async def cancel_idle(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    clear_draft(update, context)
    await update.effective_message.reply_text(
        "No active request to cancel. Choose an option from the menu below.",
        reply_markup=HOME,
    )


async def cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer("Request cancelled")
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass
    user_id = update.effective_user.id if update.effective_user else "unknown"
    clear_draft(update, context)
    log.info("User %s cancelled active conversation via Cancel button", user_id)
    await query.message.reply_text(
        "❌ Request cancelled. You can choose another option below.",
        reply_markup=HOME,
    )
    return ConversationHandler.END


def make_back_callback(expected_state: int):
    expected_name = STATE_NAMES[expected_state]

    async def _back(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        query = update.callback_query
        draft = get_draft(update, context)
        category = draft.get("category")
        if not category:
            await query.answer("Session expired")
            await query.message.reply_text(
                "Your session expired. Choose an option from the menu below.",
                reply_markup=HOME,
            )
            return ConversationHandler.END

        parts = (query.data or "").split(":")
        step_name = parts[2] if len(parts) >= 3 else ""
        if step_name != expected_name:
            await query.answer("Please use the buttons on the latest question.")
            return expected_state

        prev_state = get_previous_state(category, expected_state)
        if prev_state is None:
            await query.answer("Already at the first step.")
            return expected_state

        await query.answer("Going back")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass

        log_transition(update, category, expected_state, prev_state)
        return await send_step_prompt(query.message, category, prev_state)

    return _back


def make_skip_callback(expected_state: int):
    expected_name = STATE_NAMES[expected_state]

    async def _skip(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        query = update.callback_query
        draft = get_draft(update, context)
        category = draft.get("category")
        if not category or draft.get("submitted"):
            await query.answer("Session expired")
            await query.message.reply_text(
                "Your session expired. Choose an option from the menu below.",
                reply_markup=HOME,
            )
            clear_draft(update, context)
            return ConversationHandler.END

        parts = (query.data or "").split(":")
        step_name = parts[2] if len(parts) >= 3 else ""
        if step_name != expected_name:
            await query.answer("Please use the buttons on the latest question.")
            return expected_state

        await query.answer("Skipped")
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass

        if expected_state == EMAIL:
            draft["email"] = ""
            return await advance_from_email(query.message, update, draft)
        if expected_state == SCREENSHOT:
            draft["screenshot_file_id"] = ""
            draft["screenshot_is_document"] = False
            return await save_request(update, context)
        return expected_state

    return _skip


def make_unexpected_input_handler(current_state: int):
    hints = {
        NAME: "Please enter your name as text (2–100 characters), or tap Cancel.",
        EMAIL: "Please enter your email address as text (or tap Skip / type <code>skip</code>).",
        TOOL: "Please enter the tool or page name as text, or tap Cancel.",
        DETAILS: "Please enter your description as text, or tap Cancel.",
        EXPECTED_ACTUAL: "Please describe expected vs. actual behavior as text, or tap Cancel.",
        SCREENSHOT: "Please send a screenshot/photo, or tap Skip / type <code>skip</code>.",
    }

    async def _unexpected(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
        include_back = current_state != NAME
        include_skip = current_state in (EMAIL, SCREENSHOT)
        await update.effective_message.reply_text(
            hints[current_state],
            parse_mode=ParseMode.HTML,
            reply_markup=build_nav_keyboard(
                current_state,
                include_back=include_back,
                include_skip=include_skip,
            ),
        )
        return current_state

    return _unexpected


async def idle_text_fallback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.effective_message.reply_text(
        "Please choose one of the menu buttons, or send /start.",
        reply_markup=HOME,
    )


async def idle_media_fallback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.effective_message.reply_text(
        "Please choose one of the menu options below first, or send /start.",
        reply_markup=HOME,
    )


async def unknown_command_fallback(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    await update.effective_message.reply_text(
        "Unknown command. Send /help to see available commands or choose a menu option below.",
        reply_markup=HOME,
    )


@admin_only
async def admin_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "<b>Admin commands</b>\n"
        "/admin — show this help\n"
        "/stats — ticket totals\n"
        "/requests — latest 10 tickets\n"
        "/ticket ID — view a ticket\n"
        "/reply ID message — reply to a user\n"
        "/close ID — close a ticket\n"
        "/reopen ID — reopen a ticket",
        parse_mode=ParseMode.HTML,
    )


@admin_only
async def stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        counts = get_stats(DATABASE_PATH)
    except DatabaseError:
        await update.effective_message.reply_text("⚠️ Could not load ticket statistics.")
        return
    await update.effective_message.reply_text(
        f"📊 Tickets\nTotal: {counts['total']}\nOpen: {counts['open']}\nClosed: {counts['closed']}"
    )


@admin_only
async def requests(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        rows = get_recent_tickets(DATABASE_PATH, limit=10)
    except DatabaseError:
        await update.effective_message.reply_text("⚠️ Could not load recent tickets.")
        return
    if not rows:
        await update.effective_message.reply_text("No support tickets yet.")
        return
    lines = ["<b>Latest tickets</b>"]
    for row in rows:
        label = CATEGORY_LABELS.get(row["category"], row["category"])
        lines.append(
            f"#{row['id']} · {escape(label)} · {escape(row['full_name'])} · "
            f"<b>{escape(str(row['status']).upper())}</b>"
        )
    await update.effective_message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


@admin_only
async def ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /ticket ID")
        return
    try:
        row = get_ticket(DATABASE_PATH, int(context.args[0]))
    except DatabaseError:
        await update.effective_message.reply_text("⚠️ Could not load ticket details.")
        return
    if not row:
        await update.effective_message.reply_text("Ticket not found.")
        return

    username = f"@{row['username']}" if row.get("username") else "(no username)"
    category_label = CATEGORY_LABELS.get(row["category"], row["category"])
    admin_reply = row.get("admin_reply") or "-"
    text = (
        f"<b>Ticket #{row['id']}</b>\n"
        f"<b>Status:</b> {escape(str(row['status']).upper())}\n"
        f"<b>Category:</b> {escape(category_label)}\n"
        f"<b>Customer Name:</b> {escape(row['full_name'])}\n"
        f"<b>Email:</b> {escape(row.get('email') or 'Not provided')}\n"
        f"<b>Telegram Username:</b> {escape(username)}\n"
        f"<b>Telegram User ID:</b> <code>{row['telegram_id']}</code>\n"
        f"<b>Affected Tool:</b> {escape(row.get('tool_name') or 'Not specified')}\n"
        f"<b>Created:</b> {escape(row['created_at'])}\n"
        f"<b>Admin Reply:</b> {escape(admin_reply)}\n\n"
        f"<b>Description:</b>\n{escape(row['details'])}"
    )
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML)

    file_id = row.get("screenshot_file_id")
    if file_id:
        try:
            await update.effective_message.reply_photo(
                photo=file_id,
                caption=f"📸 Screenshot for Ticket #{row['id']}",
            )
        except TelegramError:
            try:
                await update.effective_message.reply_document(
                    document=file_id,
                    caption=f"📸 Screenshot for Ticket #{row['id']}",
                )
            except TelegramError:
                log.exception("Failed to send screenshot on /ticket %s", row["id"])


@admin_only
async def reply_to_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not context.args or len(context.args) < 2 or not context.args[0].isdigit():
        await update.effective_message.reply_text(
            "Usage: /reply ID Your message to the user"
        )
        return

    ticket_id = int(context.args[0])
    try:
        row = get_ticket(DATABASE_PATH, ticket_id)
    except DatabaseError:
        await update.effective_message.reply_text("⚠️ Could not look up ticket.")
        return
    if not row:
        await update.effective_message.reply_text("Ticket not found.")
        return

    raw_text = update.effective_message.text or ""
    match = re.match(r"^/reply(?:@\w+)?\s+\d+\s+(.+)$", raw_text, re.DOTALL)
    message = match.group(1).strip() if match else " ".join(context.args[1:]).strip()
    if not message:
        await update.effective_message.reply_text(
            "Usage: /reply ID Your message to the user"
        )
        return

    try:
        await context.bot.send_message(
            chat_id=row["telegram_id"],
            text=f"💬 <b>ORBITSTACK Support · Ticket #{ticket_id}</b>\n\n{escape(message)}",
            parse_mode=ParseMode.HTML,
        )
    except TelegramError:
        log.exception("Could not send reply to user for ticket #%s", ticket_id)
        await update.effective_message.reply_text(
            "Could not deliver the reply. The user may have blocked the bot."
        )
        return

    try:
        update_admin_reply(DATABASE_PATH, ticket_id, message)
    except DatabaseError:
        await update.effective_message.reply_text(
            f"⚠️ Reply delivered to user, but failed to save reply text on ticket #{ticket_id}."
        )
        return

    await update.effective_message.reply_text(f"✅ Reply sent for ticket #{ticket_id}.")


async def set_status(
    update: Update, context: ContextTypes.DEFAULT_TYPE, status: str
) -> None:
    cmd_name = "close" if status == "closed" else "reopen"
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text(f"Usage: /{cmd_name} ID")
        return
    ticket_id = int(context.args[0])
    try:
        updated = update_ticket_status(DATABASE_PATH, ticket_id, status)
    except DatabaseError:
        await update.effective_message.reply_text("⚠️ Could not update ticket status.")
        return

    if updated:
        await update.effective_message.reply_text(
            f"Ticket #{ticket_id} marked {status.upper()}."
        )
    else:
        await update.effective_message.reply_text("Ticket not found.")


@admin_only
async def close_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await set_status(update, context, "closed")


@admin_only
async def reopen_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await set_status(update, context, "open")


async def error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    log.error("Unhandled exception while processing update", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "⚠️ Something went wrong on our end. Please try again or send /start to return to the main menu.",
                reply_markup=HOME,
            )
        except TelegramError:
            log.exception("Failed to send error notification to user")


async def post_init(application: Application) -> None:
    await application.bot.set_my_commands(
        [
            ("start", "Start ORBITSTACK Support"),
            ("menu", "Return to main menu"),
            ("help", "Get help"),
            ("cancel", "Cancel current request"),
            ("website", "Visit ORBITSTACK Tools"),
            ("support", "Contact support"),
            ("bug", "Report a bug"),
            ("suggest", "Suggest a new tool"),
        ]
    )


def build_conversation_handler() -> ConversationHandler:
    return ConversationHandler(
        name="orbitstack_support_conversation",
        entry_points=[
            MessageHandler(filters.Regex(CATEGORY_MENU_REGEX), menu_entry),
            CommandHandler("support", support_command),
            CommandHandler("customer", customer_command),
            CommandHandler("bug", bug_command),
            CommandHandler("suggest", suggest_command),
            CommandHandler("technical", technical_command),
        ],
        states={
            NAME: [
                CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
                MessageHandler(
                    filters.Regex(WEBSITE_BUTTON_REGEX),
                    make_website_in_conversation(NAME),
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_name),
                MessageHandler(~filters.COMMAND, make_unexpected_input_handler(NAME)),
            ],
            EMAIL: [
                CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
                CallbackQueryHandler(
                    make_back_callback(EMAIL), pattern=r"^nav:back:[A-Z_]+$"
                ),
                CallbackQueryHandler(
                    make_skip_callback(EMAIL), pattern=r"^nav:skip:EMAIL$"
                ),
                MessageHandler(
                    filters.Regex(WEBSITE_BUTTON_REGEX),
                    make_website_in_conversation(EMAIL),
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_email),
                MessageHandler(~filters.COMMAND, make_unexpected_input_handler(EMAIL)),
            ],
            TOOL: [
                CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
                CallbackQueryHandler(
                    make_back_callback(TOOL), pattern=r"^nav:back:[A-Z_]+$"
                ),
                MessageHandler(
                    filters.Regex(WEBSITE_BUTTON_REGEX),
                    make_website_in_conversation(TOOL),
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_tool),
                MessageHandler(~filters.COMMAND, make_unexpected_input_handler(TOOL)),
            ],
            DETAILS: [
                CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
                CallbackQueryHandler(
                    make_back_callback(DETAILS), pattern=r"^nav:back:[A-Z_]+$"
                ),
                MessageHandler(
                    filters.Regex(WEBSITE_BUTTON_REGEX),
                    make_website_in_conversation(DETAILS),
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_details),
                MessageHandler(
                    ~filters.COMMAND, make_unexpected_input_handler(DETAILS)
                ),
            ],
            EXPECTED_ACTUAL: [
                CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
                CallbackQueryHandler(
                    make_back_callback(EXPECTED_ACTUAL), pattern=r"^nav:back:[A-Z_]+$"
                ),
                MessageHandler(
                    filters.Regex(WEBSITE_BUTTON_REGEX),
                    make_website_in_conversation(EXPECTED_ACTUAL),
                ),
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_expected_actual),
                MessageHandler(
                    ~filters.COMMAND, make_unexpected_input_handler(EXPECTED_ACTUAL)
                ),
            ],
            SCREENSHOT: [
                CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
                CallbackQueryHandler(
                    make_back_callback(SCREENSHOT), pattern=r"^nav:back:[A-Z_]+$"
                ),
                CallbackQueryHandler(
                    make_skip_callback(SCREENSHOT), pattern=r"^nav:skip:SCREENSHOT$"
                ),
                MessageHandler(
                    filters.Regex(WEBSITE_BUTTON_REGEX),
                    make_website_in_conversation(SCREENSHOT),
                ),
                MessageHandler(filters.PHOTO, get_screenshot),
                MessageHandler(filters.Document.IMAGE, get_screenshot),
                MessageHandler(filters.TEXT & ~filters.COMMAND, get_screenshot),
                MessageHandler(
                    ~filters.COMMAND, make_unexpected_input_handler(SCREENSHOT)
                ),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            CommandHandler("start", start),
            CommandHandler("menu", menu_command),
            CallbackQueryHandler(cancel_callback, pattern=r"^nav:cancel$"),
        ],
        per_chat=True,
        per_user=True,
        per_message=False,
        allow_reentry=True,
    )


def register_handlers(app: Application) -> ConversationHandler:
    conversation = build_conversation_handler()
    # Register ConversationHandler BEFORE standalone /start, /menu, /cancel, and text handlers
    # so active conversations receive state messages and fallbacks first.
    app.add_handler(conversation)

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_command))
    app.add_handler(CommandHandler("cancel", cancel_idle))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("website", website))

    app.add_handler(CommandHandler("admin", admin_help))
    app.add_handler(CommandHandler("stats", stats))
    app.add_handler(CommandHandler("requests", requests))
    app.add_handler(CommandHandler("ticket", ticket))
    app.add_handler(CommandHandler("reply", reply_to_user))
    app.add_handler(CommandHandler("close", close_ticket))
    app.add_handler(CommandHandler("reopen", reopen_ticket))

    app.add_handler(MessageHandler(filters.Regex(WEBSITE_BUTTON_REGEX), website))
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, idle_text_fallback)
    )
    app.add_handler(MessageHandler(~filters.COMMAND, idle_media_fallback))
    app.add_handler(MessageHandler(filters.COMMAND, unknown_command_fallback))

    app.add_error_handler(error_handler)
    return conversation


def build_application(token: Optional[str] = None) -> Application:
    bot_token = (token if token is not None else BOT_TOKEN).strip()
    if not bot_token:
        raise RuntimeError(
            "BOT_TOKEN is missing. Copy .env.example to .env and configure it."
        )
    app = Application.builder().token(bot_token).post_init(post_init).build()
    register_handlers(app)
    return app


async def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError(
            "BOT_TOKEN is missing. Copy .env.example to .env and configure it."
        )
    if not ADMIN_IDS:
        log.warning("ADMIN_IDS is empty. Admin notifications and commands will not work.")
    if not get_smtp_config().is_configured:
        log.warning("SMTP settings are incomplete. Email notifications will be skipped.")

    init_db(DATABASE_PATH)
    app = build_application(BOT_TOKEN)

    log.info("ORBITSTACK Support bot is starting...")
    await app.initialize()
    await post_init(app)
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    try:
        await stop_event.wait()
    finally:
        log.info("ORBITSTACK Support bot is shutting down...")
        await app.updater.stop()
        await app.stop()
        await app.shutdown()
        log.info("ORBITSTACK Support bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
