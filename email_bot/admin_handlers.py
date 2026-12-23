"""Start/accounts/renew/admin/backup handlers, email management panel, and email replacement flow.
Loaded by email_bot.main into one shared runtime context.
"""

# =============================
# TELEGRAM BOT HANDLERS
# =============================

# ===== NEW =====
from email_bot.storage import record_email_renewal_history
from email_bot import expiry
from email_bot.permissions import API_ACCESS_PERMISSION
# ==============

from email_bot.config import (bot, ADMIN_ID, logger, DATE_FORMAT, IST, DEFAULT_EXPIRY_DAYS,
    STATE_LOCK, PUBLIC_API_URL, EMAILS_PER_MANAGEMENT_PAGE, user_email_state,
    user_category_state, progress_messages, approval_state)
from email_bot.storage import APPROVED_USERS, USER_EMAIL_ASSIGNMENTS, SUB_ADMIN_USERS, SUB_ADMIN_ASSIGNMENTS, ADMIN_CAN_EDIT_EXPIRY, save_approved_users, save_sub_admin_users, save_user_email_assignments, save_sub_admin_assignments, save_admin_expiry_permissions, generate_api_token
from email_bot.expiry import (sort_user_emails_by_expiry, get_user_email_expiry, is_user_email_expired, set_user_email_expiry, remove_email_from_user, assign_emails_to_user_bulk, assign_email_to_user, replace_user_email, get_emails_for_expiry_date, renew_emails_for_user_on_date, get_user_expiring_tomorrow_emails, get_user_expiring_tomorrow_count, get_user_assigned_emails_count, default_expiry_str, parse_expiry_date, normalize_expiry_date, add_exact_subscription_days, today_ist, parse_bulk_expiry_updates, parse_email_replacement_pairs, format_user_email_expiry_summary, _get_user_email_map, _user_key, is_valid_expiry_date)
from email_bot.permissions import clean_user_label, get_user_list_label
from email_bot.permissions import is_admin, is_super_admin, is_sub_admin, get_user_display_name, get_user_permissions, get_manageable_users, update_user_commands, API_ACCESS_PERMISSION, find_duplicate_email_assignments, format_duplicate_warning, get_user_expired_emails, can_user_access_email, filter_user_emails, get_user_email_counts
from email_bot.messages import BotDesign, send_full_email_list, format_email_lines_grouped_by_date, chunk_lines, EXPIRY_FILTER_LABELS, get_user_assigned_emails, get_user_assigned_emails_with_expired
from email_bot.utils import (parse_emails, parse_admin_emails, safe_send_message,
    notify_main_admin, send_admin_channel_update_or_owner_fallback,
    get_expiring_today_grouped_for_admin, format_expiring_today_management_report,
    demote_sub_admin, send_renewal_prompt_to_user)
from email_bot.broadcast import broadcast_to_users
from email_bot.backup import create_data_backup
from email_bot import web_dispatch
from email_bot import storage
from telebot import types
import time, re, sys, os, threading
from datetime import timedelta


# Unified admin targets. Telegram users remain integer IDs; Web accounts use
# the stable callback/state form ``web_<database id>``.
def _parse_admin_target(value):
    parsed = web_dispatch.parse_user_identifier(value)
    if not parsed:
        return None
    target_type, uid = parsed
    return uid if target_type == "telegram" else f"web_{uid}"


def _callback_target(parts, index):
    """Read a target from split callback parts, including ``web_<id>``."""
    token = parts[index] if index < len(parts) else ""
    if str(token).lower() == "web" and index + 1 < len(parts):
        token = f"web_{parts[index + 1]}"
    return _parse_admin_target(token)


def _target_parts(target):
    if isinstance(target, str) and target.lower().startswith("web_"):
        return "web", int(target[4:])
    return "telegram", int(target)


def _target_exists(target):
    try:
        target_type, uid = _target_parts(target)
        return web_dispatch.user_exists(target_type, uid)
    except (TypeError, ValueError):
        return False


def _target_allowed(admin_id, target):
    try:
        target_type, uid = _target_parts(target)
        return web_dispatch.can_manage_user(admin_id, target_type, uid)
    except (TypeError, ValueError):
        return False


def _target_display_name(target):
    target_type, uid = _target_parts(target)
    return web_dispatch.get_display_name(target_type, uid)


def _target_emails(target):
    target_type, uid = _target_parts(target)
    return web_dispatch.get_emails_with_expired(target_type, uid)


def _target_email_expiry(target, email):
    target_type, uid = _target_parts(target)
    return web_dispatch.get_email_expiry(target_type, uid, email)


def _target_expired(target, email):
    target_type, uid = _target_parts(target)
    return web_dispatch.is_email_expired(target_type, uid, email)


def _target_assign(target, assignments, allow_duplicates=False):
    target_type, uid = _target_parts(target)
    return web_dispatch.assign_bulk(target_type, uid, assignments, allow_duplicates=allow_duplicates)


def _target_set_expiry(target, email, expiry_date):
    target_type, uid = _target_parts(target)
    return web_dispatch.set_expiry(target_type, uid, email, expiry_date)


def _target_remove(target, email):
    target_type, uid = _target_parts(target)
    return web_dispatch.remove_email(target_type, uid, email)


def _target_replace(target, old_email, new_email, allow_duplicates=False):
    target_type, uid = _target_parts(target)
    return web_dispatch.replace_email(target_type, uid, old_email, new_email, allow_duplicates=allow_duplicates)


def _target_filter(target, filter_key="all", search_query=None):
    target_type, uid = _target_parts(target)
    return web_dispatch.filter_emails(target_type, uid, filter_key, search_query)


def _target_counts(target):
    target_type, uid = _target_parts(target)
    return web_dispatch.get_email_counts(target_type, uid)


def _target_notify(target, text, **kwargs):
    """Notify a Telegram target or a Web target's linked Telegram chat."""
    target_type, uid = _target_parts(target)
    chat_id = uid if target_type == "telegram" else None

    if target_type == "web":
        web_user = storage.get_web_user_by_id(uid)
        if web_user:
            chat_id = web_user.get("telegram_id")

        if not chat_id:
            logger.info("Web target %s has no linked Telegram chat; notification skipped", uid)
            return False

    try:
        safe_send_message(chat_id, text, **kwargs)
        return True
    except Exception as exc:
        logger.warning("Could not notify %s target %s via Telegram chat %s: %s", target_type, uid, chat_id, exc)
        return False


# Keep the established handler names while dispatching to either backend.
_telegram_get_assigned = get_user_assigned_emails_with_expired
_telegram_get_expiry = get_user_email_expiry
_telegram_is_expired = is_user_email_expired
_telegram_set_expiry = set_user_email_expiry
_telegram_remove = remove_email_from_user
_telegram_assign_bulk = assign_emails_to_user_bulk
_telegram_replace = replace_user_email
_telegram_expired = get_user_expired_emails
_telegram_tomorrow = get_user_expiring_tomorrow_emails
_telegram_tomorrow_count = get_user_expiring_tomorrow_count
_telegram_assigned_count = get_user_assigned_emails_count
_telegram_filter = filter_user_emails
_telegram_counts = get_user_email_counts
_telegram_summary = format_user_email_expiry_summary

def get_user_assigned_emails_with_expired(target):
    return _telegram_get_assigned(target) if not isinstance(target, str) or not target.startswith("web_") else _target_emails(target)

def get_user_email_expiry(target, email):
    return _telegram_get_expiry(target, email) if not isinstance(target, str) or not target.startswith("web_") else _target_email_expiry(target, email)

def is_user_email_expired(target, email):
    return _telegram_is_expired(target, email) if not isinstance(target, str) or not target.startswith("web_") else _target_expired(target, email)

def set_user_email_expiry(target, email, expiry_date):
    return _telegram_set_expiry(target, email, expiry_date) if not isinstance(target, str) or not target.startswith("web_") else _target_set_expiry(target, email, expiry_date)

def remove_email_from_user(target, email):
    return _telegram_remove(target, email) if not isinstance(target, str) or not target.startswith("web_") else _target_remove(target, email)

def assign_emails_to_user_bulk(target, assignments, allow_duplicates=False):
    return _telegram_assign_bulk(target, assignments, allow_duplicates=allow_duplicates) if not isinstance(target, str) or not target.startswith("web_") else _target_assign(target, assignments, allow_duplicates=allow_duplicates)

def replace_user_email(target, old_email, new_email, allow_duplicates=False):
    return _telegram_replace(target, old_email, new_email, allow_duplicates=allow_duplicates) if not isinstance(target, str) or not target.startswith("web_") else _target_replace(target, old_email, new_email, allow_duplicates=allow_duplicates)

def get_user_expired_emails(target):
    return _telegram_expired(target) if not isinstance(target, str) or not target.startswith("web_") else [email for email in _target_emails(target) if _target_expired(target, email)]

def get_user_expiring_tomorrow_emails(target):
    return _telegram_tomorrow(target) if not isinstance(target, str) or not target.startswith("web_") else web_dispatch.get_expiring_tomorrow_emails(*_target_parts(target))

def get_user_expiring_tomorrow_count(target):
    return _telegram_tomorrow_count(target) if not isinstance(target, str) or not target.startswith("web_") else len(get_user_expiring_tomorrow_emails(target))

def get_user_assigned_emails_count(target):
    return _telegram_assigned_count(target) if not isinstance(target, str) or not target.startswith("web_") else len(_target_emails(target))

def filter_user_emails(target, emails=None, filter_key="all", search_query=None):
    if not isinstance(target, str) or not target.startswith("web_"):
        return _telegram_filter(target, emails, filter_key, search_query)
    return _target_filter(target, filter_key, search_query)

def get_user_email_counts(target):
    return _telegram_counts(target) if not isinstance(target, str) or not target.startswith("web_") else _target_counts(target)

def format_user_email_expiry_summary(target):
    return _telegram_summary(target) if not isinstance(target, str) or not target.startswith("web_") else web_dispatch.web_expiry_summary(_target_parts(target)[1])

# ... rest of file unchanged (all other functions remain as before)


# =============================
# TELEGRAM BOT HANDLERS
# =============================

# ===== NEW =====
# API_ACCESS_PERMISSION already imported
# ==============

@bot.message_handler(commands=['start'])
def handle_start(message):
    user_email_state.pop(message.chat.id, None)
    user_id = message.from_user.id
    
    # --- OPTIMIZATION START: Cache the user name immediately ---
    try:
        full_name = f"{message.from_user.first_name} {message.from_user.last_name or ''}".strip()
        display_name = f"@{message.from_user.username}" if message.from_user.username else full_name
        
        # If user is approved, update their cached name to ensure admin panel is fast
        if user_id in APPROVED_USERS:
            # Update name if it changed or if we never saved it
            if 'name' not in APPROVED_USERS[user_id] or APPROVED_USERS[user_id]['name'] != display_name:
                APPROVED_USERS[user_id]['name'] = display_name
                save_approved_users() # Save to file so we don't fetch from API next time
    except Exception as e:
        logger.error(f"Error caching user name in handle_start: {e}")
    # --- OPTIMIZATION END ---
    
    # If user is not yet approved in Telegram, check if they are linked to an approved Web user
    if user_id != ADMIN_ID and user_id not in APPROVED_USERS:
        try:
            linked_web_id = storage.get_web_user_id_for_telegram_id(user_id)
            if linked_web_id is not None:
                storage.sync_web_telegram_link(linked_web_id, user_id)
        except Exception as e:
            logger.error(f"Error checking linked web user for telegram {user_id}: {e}")

    update_user_commands(user_id)
    
    if user_id == ADMIN_ID:
        pass
    elif not _target_exists(user_id):
        # Only notify the main admin (bot owner) about new user requests
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['approve']} Approve", callback_data=f"approve_{user_id}"),
            types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['deny']} Deny", callback_data=f"disapprove_{user_id}")
        )
        
        full_name = f"{message.from_user.first_name} {message.from_user.last_name or ''}".strip()
        
        request_msg = BotDesign.access_request(
            full_name,
            message.from_user.username or "N/A",  
            user_id
        )
        
        # Only send to main admin (bot owner), NOT to sub admins
        try:
            bot.send_message(ADMIN_ID, request_msg, reply_markup=markup)
        except Exception as e:
            logger.error(f"Could not send access request for user {user_id} to main admin: {e}")

        # Tell the user their request is pending and give them their user ID
        bot.send_message(
            message.chat.id,
            f"⏳ Your access request has been sent to the owner.\n\n"
            f"🏷 Your User ID: `{user_id}`\n\n"
            f"Give this User ID to the admin to get approved.\n"
            f"Please wait for approval.",
            parse_mode="Markdown"
        )
        return
    
    if message.chat.id in user_email_state:
        del user_email_state[message.chat.id]
    if message.chat.id in user_category_state:
        del user_category_state[message.chat.id]
    if message.chat.id in progress_messages:
        del progress_messages[message.chat.id]
    
    assigned_emails = get_user_assigned_emails(user_id)
    
    if not is_super_admin(user_id) and not assigned_emails:
        bot.send_message(
            message.chat.id,
            "🔒 You don't have any emails assigned yet. Please contact an admin to get emails assigned."
        )
        return
    
    # ===== NEW: API Access Info for users with permission =====
    user_perms = get_user_permissions(user_id)
    has_api_access = API_ACCESS_PERMISSION in user_perms
    
    if has_api_access:
        # Ensure they have a token (generate if missing)
        token = None
        if user_id in APPROVED_USERS and isinstance(APPROVED_USERS[user_id], dict):
            token = APPROVED_USERS[user_id].get('api_token')
        if not token:
            token = generate_api_token(user_id)
            if token:
                # update_user_commands will be called later to add /mytoken
                pass
        
        # Build instructions with public URL
        public_url = PUBLIC_API_URL or "https://your-bot-domain.com"  # fallback
        api_instructions = (
            f"\n\n🔌 **API ACCESS ENABLED**\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Your API token:\n`{token}`\n\n"
            f"**How to use in your website:**\n"
            f"1. Send this token in the `Authorization: Bearer <token>` header.\n"
            f"2. Use these endpoints at `{public_url}`:\n"
            f"   🔸 GET `/api/emails` — list your assigned emails\n"
            f"   🔸 GET `/api/permissions` — list your categories\n"
            f"   🔸 POST `/api/fetch` — fetch email content\n"
            f"3. Example: `{public_url}/api/emails`\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🔄 You can manage your token anytime with `/mytoken`."
        )
    else:
        api_instructions = ""
    # ==========================================================
    
    if not is_super_admin(user_id):
        welcome = "Welcome! To begin, please enter the email address you need to access."
        if has_api_access:
            welcome += api_instructions
        bot.send_message(
            message.chat.id,
            welcome,
            reply_markup=types.ForceReply(selective=True)
        )
    else:
        welcome = BotDesign.welcome_message() + "\n\nPlease enter your email address(es):"
        bot.send_message(
            message.chat.id,
            welcome,
            reply_markup=types.ForceReply(selective=True)
        )


# ===== NEW COMMAND: /mytoken =====
@bot.message_handler(commands=['mytoken'])
def handle_my_token(message):
    user_id = message.from_user.id
    if not _target_exists(user_id):
        bot.reply_to(message, "🔒 You are not approved to use this bot.")
        return
    if API_ACCESS_PERMISSION not in get_user_permissions(user_id):
        bot.reply_to(message, "🔒 You do not have permission to access the API. Contact an admin.")
        return

    # Generate or retrieve token
    token = None
    if user_id in APPROVED_USERS and isinstance(APPROVED_USERS[user_id], dict):
        token = APPROVED_USERS[user_id].get('api_token')

    if not token:
        token = generate_api_token(user_id)
        if not token:
            bot.reply_to(message, "❌ Failed to generate token. Please contact admin.")
            return

    _send_token_message(message.chat.id, token)


def _send_token_message(chat_id, token, message_id=None):
    """Formats and sends/edits the API token message with an inline regenerate button."""
    public_url = PUBLIC_API_URL or "https://your-bot-domain.com"
    msg = (
        "💎 **YOUR API TOKEN**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"`{token}`\n\n"
        "Use it in the `Authorization: Bearer <token>` header.\n\n"
        f"**API Base URL:** `{public_url}`\n\n"
        "**Available endpoints:**\n"
        "🔹 GET `/api/emails` — list your assigned emails\n"
        "🔹 GET `/api/permissions` — list your categories\n"
        "🔹 POST `/api/fetch` — fetch email content\n\n"
        "⚠️ *Keep this token secret. If compromised, revoke it immediately using the button below.*"
    )

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔄 Revoke & Regenerate Token", callback_data="regen_api_token"))

    if message_id:
        try:
            bot.edit_message_text(msg, chat_id=chat_id, message_id=message_id, reply_markup=markup, parse_mode="Markdown")
        except Exception:
            pass
    else:
        bot.send_message(chat_id, msg, reply_markup=markup, parse_mode="Markdown")


@bot.callback_query_handler(func=lambda call: call.data == "regen_api_token")
def handle_regen_token(call):
    user_id = call.from_user.id
    if user_id not in APPROVED_USERS or API_ACCESS_PERMISSION not in get_user_permissions(user_id):
        bot.answer_callback_query(call.id, "🔒 Access denied.", show_alert=True)
        return

    # Generate a new token (this overwrites the old one in storage, revoking the old one instantly)
    new_token = generate_api_token(user_id)
    if new_token:
        bot.answer_callback_query(call.id, "✅ Token revoked and regenerated successfully!", show_alert=True)
        _send_token_message(call.message.chat.id, new_token, call.message.message_id)
    else:
        bot.answer_callback_query(call.id, "❌ Failed to regenerate token.", show_alert=True)
# ============================================================


@bot.message_handler(commands=['accounts', 'emails'])
def handle_my_accounts(message):
    """Allows users to view all assigned emails grouped by expiry date."""
    user_id = message.from_user.id
    if not _target_exists(user_id):
        return
    
    assigned_emails = get_user_assigned_emails_with_expired(user_id)
    
    if not assigned_emails:
        bot.send_message(
            message.chat.id,
            "💎 **MY ACCOUNTS** 💎\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "🔒 No emails are currently assigned to you.\n"
            "Please contact an admin to get access.\n"
            "━━━━━━━━━━━━━━━━━━━━━"
        )
        return
    
    lines = format_email_lines_grouped_by_date(
        user_id,
        assigned_emails,
        markdown=False,
        include_status=True,
        numbered=False
    )
    
    footer = (
        f"\n━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 Total Assigned: {len(assigned_emails)}\n"
        f"━━━━━━━━━━━━━━━━━━━━━"
    )
    
    chunks = chunk_lines(
        lines,
        header="💎 **MY ACCOUNTS** 💎\n━━━━━━━━━━━━━━━━━━━━━\n",
        footer=footer,
        max_chars=3400
    )
    
    for chunk in chunks:
        try:
            bot.send_message(message.chat.id, chunk)
            time.sleep(0.1)
        except Exception as e:
            logger.error(f"Error sending accounts message chunk: {e}")
            bot.send_message(message.chat.id, "❌ Error displaying part of the list.")


@bot.message_handler(commands=['renew', 'Renew'])
def handle_user_renew_command(message):
    """Show the user's emails that are due for renewal tomorrow with Renew/Not Renew buttons."""
    user_id = message.from_user.id
    if not _target_exists(user_id):
        return
        
    tomorrow_str = (today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    emails_tomorrow = get_emails_for_expiry_date(user_id, tomorrow_str)
    
    if not emails_tomorrow:
        bot.send_message(
            message.chat.id,
            "📅 **Tomorrow's Renewal**\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            f"Date: {tomorrow_str}\n\n"
            "✅ You do not have any email expiring tomorrow."
        )
        return
        
    # Force is True because /renew is user-requested; even if they missed the scheduled prompt,
    # this command should show the buttons again.
    sent = send_renewal_prompt_to_user(user_id, tomorrow_str, reason="renew_command", force=True)
    if not sent:
        bot.send_message(message.chat.id, "❌ Could not show renewal options. Please contact admin.")


@bot.message_handler(commands=['approve'])
def handle_approve_command(message):
    """Allows a sub-admin to approve a user by their ID."""
    approver_id = message.from_user.id
    
    # This command is primarily for sub-admins. Super admin can use the buttons.
    if not is_admin(approver_id):
        bot.reply_to(message, "🔒 This is an admin command.")
        return

    # --- Parse User ID ---
    try:
        parts = message.text.split()
        if len(parts) < 2 or not parts[1].isdigit():
            bot.reply_to(message, "❌ Please provide a valid User ID.\nUsage: `/approve 123456789`")
            return
        user_id_to_approve = int(parts[1])
    except (ValueError, IndexError):
        bot.reply_to(message, "❌ Invalid format.\nUsage: `/approve 123456789`")
        return

    # --- Validate ---
    if user_id_to_approve in APPROVED_USERS:
        approver_display = get_user_display_name(APPROVED_USERS[user_id_to_approve].get('approved_by', ''))
        bot.reply_to(message, f"✅ This user has already been approved by {approver_display}.")
        return

    # --- Initiate Approval Process ---
    approval_state[approver_id] = {"target_user": user_id_to_approve, "permissions": []}
    
    markup = types.InlineKeyboardMarkup(row_width=1)

    # Determine which permissions the current admin can grant
    grantable_permissions = []
    if is_super_admin(approver_id):
        # ===== NEW: Added "API Access" =====
        grantable_permissions = ["Household", "Reset", "Login Code", "Verify Email", "TV Login", "Verification Code", "Verification Code After Login", API_ACCESS_PERMISSION]
        # ===================================
    elif is_sub_admin(approver_id):
        # Sub admins can only grant permissions THEY have.
        own_permissions = get_user_permissions(approver_id)
        grantable_permissions = list(dict.fromkeys(own_permissions))

    for cat in grantable_permissions:
        markup.add(types.InlineKeyboardButton(f"🔲 {cat}", callback_data=f"grant_perm_{user_id_to_approve}_{cat}"))
    
    markup.add(types.InlineKeyboardButton("✅ Confirm Approval", callback_data=f"confirm_approval_{user_id_to_approve}"))
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_approval"))
    
    user_display = get_user_display_name(user_id_to_approve)

    # Send a new message for the approval panel
    bot.send_message(
        message.chat.id,
        f"🔑 Approving User: {user_display}\nSelect permissions to grant:",
        reply_markup=markup
    )


def _build_admin_panel_markup(user_id):
    """Build symmetrical 2-column rectangular inline keyboard for the admin panel."""
    markup = types.InlineKeyboardMarkup(row_width=2)

    # Check for pending count
    pending_count = 0
    if is_super_admin(user_id):
        try:
            conn = storage.get_db_connection()
            row = conn.execute("SELECT COUNT(*) FROM web_users WHERE approved = 0").fetchone()
            conn.close()
            if row:
                pending_count = row[0]
        except Exception:
            pass

    web_btn_text = f"🌐 Web Users ({pending_count} ⏳)" if pending_count > 0 else "🌐 Web Users"

    # Row 1: User management
    markup.row(
        types.InlineKeyboardButton("👥 Bot Users", callback_data="admin_users"),
        types.InlineKeyboardButton(web_btn_text, callback_data="admin_web_users"),
    )
    # Row 2: Email actions
    markup.row(
        types.InlineKeyboardButton("📧 Email Management", callback_data="admin_emails"),
        types.InlineKeyboardButton("🔄 Replace Email", callback_data="admin_replace_email"),
    )
    # Row 3: Expiry & Search
    markup.row(
        types.InlineKeyboardButton("⏳ Expiring Tomorrow", callback_data="expiring_today"),
        types.InlineKeyboardButton("🔍 Search Email/User", callback_data="search_email_user"),
    )
    # Row 4: Stats & Overview
    markup.row(
        types.InlineKeyboardButton("📊 System Stats", callback_data="admin_stats"),
        types.InlineKeyboardButton("🔄 Refresh", callback_data="admin_stats_refresh"),
    )
    # System controls for Super Admin
    if is_super_admin(user_id):
        markup.row(
            types.InlineKeyboardButton("👑 Admin Management", callback_data="admin_admins"),
            types.InlineKeyboardButton("📢 Broadcast System", callback_data="admin_broadcast"),
        )
        markup.row(
            types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP.get('restart', '🔄')} Restart Bot", callback_data="admin_restart"),
            types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP.get('backup', '📦')} Backup Data", callback_data="admin_backup"),
        )
    return markup


@bot.message_handler(commands=['admin'])
def handle_admin_panel(message):
    user_email_state.pop(message.chat.id, None)
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "🚫 Command not recognized. Use /start to begin.")
        return

    markup = _build_admin_panel_markup(message.from_user.id)
    bot.send_message(
        message.chat.id,
        BotDesign.admin_panel_main(message.from_user.id),
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.message_handler(commands=['stats'])
def handle_stats_command(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "🚫 Command not recognized. Use /start to begin.")
        return
    text = BotDesign.admin_panel_main(message.from_user.id)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("🔄 Refresh Stats", callback_data="admin_stats_refresh"),
        types.InlineKeyboardButton("🔙 Admin Panel", callback_data="back_to_admin")
    )
    bot.send_message(message.chat.id, text, reply_markup=markup, parse_mode="Markdown")


@bot.callback_query_handler(func=lambda call: call.data in ("admin_stats", "admin_stats_refresh"))
def handle_admin_stats_callback(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return
    text = BotDesign.admin_panel_main(call.from_user.id)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("🔄 Refresh Stats", callback_data="admin_stats_refresh"),
        types.InlineKeyboardButton("🔙 Admin Panel", callback_data="back_to_admin")
    )
    try:
        bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=markup, parse_mode="Markdown")
        bot.answer_callback_query(call.id, "✅ Stats refreshed")
    except Exception:
        bot.send_message(call.message.chat.id, text, reply_markup=markup, parse_mode="Markdown")


@bot.message_handler(commands=['backup'])
def handle_backup_command(message):
    if not is_super_admin(message.from_user.id):
        bot.send_message(message.chat.id, "🔒 Only the super admin can backup data.")
        return
        
    try:
        backed_up_files, backup_dir = create_data_backup()
        bot.send_message(
            message.chat.id,
            BotDesign.backup_success_message(backed_up_files)
        )
        
        for file_name in backed_up_files:
            file_path = os.path.join(backup_dir, file_name)
            with open(file_path, 'rb') as f:
                bot.send_document(message.chat.id, f)
                
    except Exception as e:
        bot.send_message(
            message.chat.id,
            f"❌ Backup failed: {str(e)}"
        )


@bot.callback_query_handler(func=lambda call: call.data == "admin_backup")
def handle_backup_callback(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access Denied: Super Admin only.", show_alert=True)
        return

    try:
        backed_up_files, backup_dir = create_data_backup()
        
        bot.edit_message_text(
            BotDesign.backup_success_message(backed_up_files),
            chat_id=call.message.chat.id,
            message_id=call.message.message_id
        )
        
        for file_name in backed_up_files:
            file_path = os.path.join(backup_dir, file_name)
            with open(file_path, 'rb') as f:
                bot.send_document(call.message.chat.id, f)
                
    except Exception as e:
        logger.error(f"Failed to create backup: {e}")
        bot.send_message(call.message.chat.id, f"❌ Backup failed: {e}")


@bot.callback_query_handler(func=lambda call: call.data == "admin_restart")
def handle_restart_callback(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access Denied: Super Admin only.", show_alert=True)
        return

    try:
        bot.answer_callback_query(call.id, "Restarting...")
        bot.edit_message_text(
            "🔄 **SYSTEM RESTART**\n\nBot is restarting now. Please wait a moment...",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id
        )
        
        save_approved_users()
        save_sub_admin_users()
        save_user_email_assignments()
        
        os.execv(sys.executable, [sys.executable] + sys.argv)
        
    except Exception as e:
        logger.error(f"Failed to restart bot: {e}")
        bot.send_message(call.message.chat.id, f"❌ Restart failed: {e}")


@bot.callback_query_handler(func=lambda call: call.data == "admin_emails")
def handle_email_management(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return
        
    # Get the list of users this admin is allowed to see and manage
    manageable_user_ids = get_manageable_users(call.from_user.id, include_self=True)
    
    buttons = []
    visible_telegram_ids = set()
    seen_web_ids = set()
    for uid in manageable_user_ids:
        # Super admin's emails are not managed through this panel
        # Web-user email assignments are managed exclusively from Web manage.
        if uid == ADMIN_ID or uid not in APPROVED_USERS:
            continue

        visible_telegram_ids.add(int(uid))
            
        try:
            info = storage.get_combined_user_info(uid)
            if info.get('web_id'):
                try:
                    seen_web_ids.add(int(info['web_id']))
                except (TypeError, ValueError):
                    pass
            user_display = info.get('display_label') or get_user_list_label(uid)
            
            if is_sub_admin(uid):
                display_text = f"👑 {user_display}"
            else:
                display_text = f"👤 {user_display}"

            email_count = get_user_assigned_emails_count(uid)
            expiring_tomorrow_count = get_user_expiring_tomorrow_count(uid)
            display_text = f"{display_text} | 📧 {email_count} | ⏳ {expiring_tomorrow_count}"
            
            buttons.append(types.InlineKeyboardButton(
                display_text,  
                callback_data=f"manage_emails_{uid}"
            ))
        except Exception as e:
            logger.error(f"Error getting user info for {uid}: {str(e)}")
            buttons.append(types.InlineKeyboardButton(
                "User",
                callback_data=f"manage_emails_{uid}"
            ))

    # Web-only accounts are available to the super-admin in the same panel.
    if is_super_admin(call.from_user.id):
        for account in storage.list_unified_accounts(include_pending=False):
            web_id = account.get("web_id")
            if web_id is None:
                continue
            try:
                if int(web_id) in seen_web_ids:
                    continue
            except (TypeError, ValueError):
                pass
            linked_telegram_id = account.get("telegram_id") or storage.get_telegram_id_for_web_user(web_id)
            if linked_telegram_id is not None:
                try:
                    if int(linked_telegram_id) in visible_telegram_ids or int(linked_telegram_id) == ADMIN_ID:
                        continue
                except (TypeError, ValueError):
                    pass
            target = f"web_{web_id}"
            try:
                info = storage.get_combined_user_info(target)
                display = info.get('display_label') or clean_user_label(account.get("username"), account.get("full_name"))
                count = get_user_assigned_emails_count(target)
                tomorrow = get_user_expiring_tomorrow_count(target)
                buttons.append(types.InlineKeyboardButton(
                    f"{display} | 📧 {count} | ⏳ {tomorrow}",
                    callback_data=f"manage_emails_{target}"
                ))
            except Exception as exc:
                logger.warning("Could not add web user %s to email management: %s", target, exc)
    
    if not buttons:
        try:
            markup_empty = types.InlineKeyboardMarkup()
            markup_empty.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))

            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text="💎 **EMAIL MANAGEMENT** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 You have no users to manage emails for.\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
                reply_markup=markup_empty
            )
        except Exception:
            pass
        return
    
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔍 Search Email/User", callback_data="search_email_user"))
    markup.add(types.InlineKeyboardButton("⏳ Who's Expiring Tomorrow", callback_data="expiring_today"))

    for btn in buttons:
        markup.add(btn)
    
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text="💎 **EMAIL MANAGEMENT** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 Select a user to manage their assigned emails:\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            reply_markup=markup
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "expiring_today")
def handle_expiring_today_management(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        except Exception:
            pass
        return

    today_str, grouped = get_expiring_today_grouped_for_admin(call.from_user.id)

    markup = types.InlineKeyboardMarkup(row_width=1)
    for target_user_id, emails in grouped[:45]:
        user_display = _target_display_name(target_user_id)
        display = user_display
        if len(display) > 24:
            display = display[:21] + "..."
        markup.add(types.InlineKeyboardButton(
            f"🔄 Renew {display} ({len(emails)})",
            callback_data=f"admin_renew_today|{target_user_id}"
        ))

    if grouped:
        markup.add(types.InlineKeyboardButton("🔄 Renew ALL Expiring Tomorrow", callback_data="admin_renew_today_all"))

    markup.add(types.InlineKeyboardButton("🔄 Refresh", callback_data="expiring_today"))
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))

    try:
        # Send as plain text because user names/emails can contain Markdown characters
        # like _, *, [, ], etc. Telegram throws "can't parse entities" otherwise.
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=format_expiring_today_management_report(call.from_user.id),
            reply_markup=markup
        )
    except Exception as e:
        logger.error(f"Failed to show expiring tomorrow report: {e}")
        bot.send_message(
            call.message.chat.id,
            format_expiring_today_management_report(call.from_user.id),
            reply_markup=markup
        )

    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("admin_renew_today|"))
def handle_admin_renew_today_for_user(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    try:
        target_user_id = _user_key(call.data.split("|", 1)[1])
    except Exception:
        bot.answer_callback_query(call.id, "Invalid user.", show_alert=True)
        return

    manageable_users = set(get_manageable_users(call.from_user.id, include_self=True))
    if target_user_id not in manageable_users and not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "You cannot manage this user.", show_alert=True)
        return

    tomorrow_str = (today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    user_display = get_user_display_name(target_user_id)
    admin_display = get_user_display_name(call.from_user.id)

    renewed_lines, skipped_lines = renew_emails_for_user_on_date(
        target_user_id,
        tomorrow_str,
        admin_user_id=call.from_user.id
    )

    if renewed_lines:
        message = (
            "✅ Admin Renewal Done\n"
            f"Admin: {admin_display} ({call.from_user.id})\n"
            f"User: {user_display} ({target_user_id})\n"
            "Status: Renewed for exactly 30 days\n\n"
            + "\n".join(renewed_lines)
        )
        if skipped_lines:
            message += "\n\nSkipped:\n" + "\n".join(skipped_lines)

        notify_main_admin(message)
        send_admin_channel_update_or_owner_fallback(message.replace("Admin Renewal Done", "Admin Renewal Update"))

        try:
            bot.send_message(
                int(target_user_id),
                "🔄 Your email subscription has been renewed by admin for exactly 30 days.\n\n"
                + "\n".join(renewed_lines)
            )
        except Exception as e:
            logger.error(f"Could not notify renewed user {target_user_id}: {e}")

        bot.answer_callback_query(call.id, "Renewed for 30 days!")

    else:
        message = (
            "⚠️ Admin Renewal Failed\n"
            f"Admin: {admin_display} ({call.from_user.id})\n"
            f"User: {user_display} ({target_user_id})\n"
            f"Date: {tomorrow_str}\n"
            "Reason: No emails expiring tomorrow were found."
        )
        if skipped_lines:
            message += "\n\nSkipped:\n" + "\n".join(skipped_lines)

        notify_main_admin(message)
        bot.answer_callback_query(call.id, "No expiring email found.", show_alert=True)

    call.data = "expiring_today"
    handle_expiring_today_management(call)


@bot.callback_query_handler(func=lambda call: call.data == "admin_renew_today_all")
def handle_admin_renew_today_all(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    tomorrow_str, grouped = get_expiring_today_grouped_for_admin(call.from_user.id)
    admin_display = get_user_display_name(call.from_user.id)
    all_renewed = []
    total_users = 0

    for target_user_id, _emails in grouped:
        renewed_lines, skipped_lines = renew_emails_for_user_on_date(
            target_user_id,
            tomorrow_str,
            admin_user_id=call.from_user.id
        )
        if renewed_lines:
            total_users += 1
            user_display = get_user_display_name(target_user_id)
            all_renewed.append(f"\n👤 {user_display} ({target_user_id})")
            all_renewed.extend(renewed_lines[:30])
            if len(renewed_lines) > 30:
                all_renewed.append(f"  ... and {len(renewed_lines) - 30} more")

            try:
                bot.send_message(
                    int(target_user_id),
                    "🔄 Your email subscription has been renewed by admin for exactly 30 days.\n\n"
                    + "\n".join(renewed_lines[:50])
                )
            except Exception as e:
                logger.error(f"Could not notify renewed user {target_user_id}: {e}")

    if all_renewed:
        message = (
            "✅ Bulk Admin Renewal Done\n"
            f"Admin: {admin_display} ({call.from_user.id})\n"
            f"Users renewed: {total_users}\n"
            "Status: Renewed for exactly 30 days\n"
            + "\n".join(all_renewed)
        )
        notify_main_admin(message)
        send_admin_channel_update_or_owner_fallback(message.replace("Bulk Admin Renewal Done", "Bulk Admin Renewal Update"))

        bot.answer_callback_query(call.id, f"Renewed {total_users} user(s)!")

    else:
        bot.answer_callback_query(call.id, "No expiring emails found.", show_alert=True)

    call.data = "expiring_today"
    handle_expiring_today_management(call)


def _parse_manage_emails_callback(callback_data):
    """Parse callbacks like manage_emails_123, manage_emails_123_f_expired_p_2."""
    parts = str(callback_data).split("_")
    user_id = _callback_target(parts, 2)
    page = 0
    filter_key = "all"

    idx = 4 if len(parts) > 3 and parts[2].lower() == "web" else 3
    while idx < len(parts):
        if parts[idx] == "f" and idx + 1 < len(parts):
            filter_key = parts[idx + 1]
            idx += 2
        elif parts[idx] == "p" and idx + 1 < len(parts):
            try:
                page = int(parts[idx + 1])
            except (TypeError, ValueError):
                page = 0
            idx += 2
        else:
            idx += 1

    if filter_key not in EXPIRY_FILTER_LABELS:
        filter_key = "all"

    return user_id, max(0, page), filter_key


def _manage_emails_callback(user_id, filter_key="all", page=0):
    filter_key = filter_key if filter_key in EXPIRY_FILTER_LABELS else "all"
    return f"manage_emails_{user_id}_f_{filter_key}_p_{max(0, int(page or 0))}"


def _build_user_email_management_markup(user_id, filtered_email_count, page=0, filter_key="all"):
    """Build lightweight paginated controls for a user's emails with filters and bulk actions."""
    page = max(0, int(page or 0))
    filter_key = filter_key if filter_key in EXPIRY_FILTER_LABELS else "all"
    total_pages = max(1, (filtered_email_count + EMAILS_PER_MANAGEMENT_PAGE - 1) // EMAILS_PER_MANAGEMENT_PAGE)
    
    if page >= total_pages:
        page = total_pages - 1

    counts = get_user_email_counts(user_id)

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton(f"📋 All ({counts['all']})", callback_data=_manage_emails_callback(user_id, "all", 0)),
        types.InlineKeyboardButton(f"✅ Active ({counts['active']})", callback_data=_manage_emails_callback(user_id, "active", 0))
    )
    markup.add(
        types.InlineKeyboardButton(f"❌ Expired ({counts['expired']})", callback_data=_manage_emails_callback(user_id, "expired", 0))
    )

    markup.add(types.InlineKeyboardButton(
        "➕ Assign New Email(s)",
        callback_data=f"assign_email_{user_id}"
    ))

    if counts["all"]:
        markup.row(
            types.InlineKeyboardButton("🔄 Renew Selected", callback_data=f"renew_selected_emails_{user_id}"),
            types.InlineKeyboardButton("📅 Edit Expiry Date", callback_data=f"edit_expiry_{user_id}")
        )
        markup.row(
            types.InlineKeyboardButton("🗑️ Remove Multiple", callback_data=f"bulk_remove_emails_{user_id}"),
            types.InlineKeyboardButton("🔄 Replace Email", callback_data=f"replace_email_{user_id}")
        )

        if counts["expired"]:
            markup.row(
                types.InlineKeyboardButton("🔄 Renew All Expired", callback_data=f"bulk_renew_expired_{user_id}"),
                types.InlineKeyboardButton("🗑️ Leave & Remove Expired", callback_data=f"keep_expired_{user_id}")
            )

        if total_pages > 1:
            nav_buttons = []
            if page > 0:
                nav_buttons.append(types.InlineKeyboardButton(
                    "⬅️ Previous 50",
                    callback_data=_manage_emails_callback(user_id, filter_key, page - 1)
                ))
            nav_buttons.append(types.InlineKeyboardButton(
                f"📄 {page + 1}/{total_pages}",
                callback_data=_manage_emails_callback(user_id, filter_key, page)
            ))
            if page < total_pages - 1:
                nav_buttons.append(types.InlineKeyboardButton(
                    "▶️ Next 50",
                    callback_data=_manage_emails_callback(user_id, filter_key, page + 1)
                ))
            markup.row(*nav_buttons)

    if isinstance(user_id, str) and user_id.startswith("web_"):
        web_id = user_id[4:]
        markup.row(
            types.InlineKeyboardButton("🔙 Back to Web User", callback_data=f"web_info_{web_id}"),
            types.InlineKeyboardButton("🔙 Back to Web Users", callback_data="admin_web_users")
        )
    else:
        markup.row(
            types.InlineKeyboardButton("🔙 Back to User", callback_data=f"edit_{user_id}"),
            types.InlineKeyboardButton("🔙 Back to Users", callback_data="admin_users")
        )
    markup.row(
        types.InlineKeyboardButton("🔙 Back to Email Management", callback_data="admin_emails"),
        types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
    )
    return markup, page


@bot.callback_query_handler(func=lambda call: call.data.startswith("manage_emails_"))
def handle_manage_user_emails(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return

    try:
        user_id, page, filter_key = _parse_manage_emails_callback(call.data)
    except Exception:
        try:
            bot.answer_callback_query(call.id, "Invalid request", show_alert=True)
        except Exception:
            pass
        return

    # Check authorization - super admin can manage anyone, sub-admin only their assigned users
    if is_super_admin(call.from_user.id):
        if not _target_exists(user_id):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, user_id):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    try:
        user_display = _target_display_name(user_id)
        all_assigned_emails = get_user_assigned_emails_with_expired(user_id)
        assigned_emails = filter_user_emails(user_id, all_assigned_emails, filter_key=filter_key)
        
        markup, page = _build_user_email_management_markup(user_id, len(assigned_emails), page, filter_key=filter_key)

        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=BotDesign.user_email_assignment_message(
                    user_display,
                    user_id,
                    assigned_emails,
                    page=page,
                    filter_key=filter_key,
                    overall_total=len(all_assigned_emails)
                ),
                reply_markup=markup
            )
        except Exception as edit_error:
            # Ignore Telegram's harmless "message is not modified" error, log everything else.
            if "message is not modified" not in str(edit_error).lower():
                logger.error(f"Error editing user email page for {user_id}: {edit_error}")

        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Error managing user emails for {user_id}: {str(e)}")
        try:
            bot.answer_callback_query(call.id, "Error loading user data")
        except Exception:
            pass


def _send_user_email_management_panel(chat_id, user_id, page=0):
    """Sends a new message with the user's paginated email management panel."""
    if not is_admin(chat_id):
        return
        
    try:
        user_display = _target_display_name(user_id)
        all_assigned_emails = get_user_assigned_emails_with_expired(user_id)
        assigned_emails = filter_user_emails(user_id, all_assigned_emails, filter_key="all")
        
        markup, page = _build_user_email_management_markup(user_id, len(assigned_emails), page, filter_key="all")

        bot.send_message(
            chat_id,
            text=BotDesign.user_email_assignment_message(
                user_display,
                user_id,
                assigned_emails,
                page=page,
                filter_key="all",
                overall_total=len(all_assigned_emails)
            ),
            reply_markup=markup
        )
    except Exception as e:
        logger.error(f"Error sending user email management panel for {user_id}: {str(e)}")
        markup_err = types.InlineKeyboardMarkup()
        markup_err.add(types.InlineKeyboardButton("🔙 Back to Email Management", callback_data="admin_emails"))
        bot.send_message(chat_id, f"❌ Error loading user data for ID {user_id}.", reply_markup=markup_err)


@bot.callback_query_handler(func=lambda call: call.data.startswith("skip_email_assignment_"))
def handle_skip_email_assignment(call):
    """Skip the automatic post-approval/post-permission email assignment prompt."""
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    try:
        target_user = _callback_target(call.data.split("_"), 3)
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid request", show_alert=True)
        return

    state = user_email_state.get(call.message.chat.id, {})
    if isinstance(state, dict) and state.get("action") in ("assign_email", "assign_email_collect", "assign_email_confirm_duplicates") and state.get("target_user") == target_user:
        del user_email_state[call.message.chat.id]

    try:
        markup_skip = types.InlineKeyboardMarkup()
        markup_skip.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))
        bot.edit_message_text(
            "✅ Email assignment skipped. You can assign emails later from Email Management.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=markup_skip
        )
    except Exception:
        pass
    bot.answer_callback_query(call.id, "Skipped")


@bot.callback_query_handler(func=lambda call: call.data.startswith("assign_email_"))
def handle_assign_email(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "Access denied")
        except Exception:
            pass
        return
        
    try:
        user_id = _callback_target(call.data.split("_"), 2)
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return
    
    # Security check - allow super admin to manage anyone, sub-admin to manage assigned users
    if is_super_admin(call.from_user.id):
        # Super admin can manage all approved users
        if not _target_exists(user_id):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        # Sub-admin can only manage their assigned users
        if not _target_allowed(call.from_user.id, user_id):
            bot.answer_callback_query(call.id, "You can only manage users assigned to you.", show_alert=True)
            return
        
    user_email_state[call.message.chat.id] = {"action": "assign_email_collect", "target_user": user_id, "emails": [], "unauthorized": []}
    
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data=f"manage_emails_{user_id}"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"💎 **ASSIGN EMAILS** 💎\n"
                 f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                 f"Paste the full email list for user `{user_id}`.\n\n"
                 f"You can send 100+ emails across multiple messages.\n"
                 f"I will keep collecting them.\n\n"
                 f"**Duration buttons will appear after you paste emails.**\n"
                 f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            reply_markup=markup,
            parse_mode="Markdown"
        )
    except Exception:
        pass


# =============================
# EXPIRY DURATION BUTTON HANDLERS
# =============================

def _calc_expiry_from_days(days):
    """Calculate expiry date string from today + N days."""
    from datetime import timedelta
    return (today_ist() + timedelta(days=days)).strftime(DATE_FORMAT)

def _auto_delete_message(chat_id, message_id, delay_seconds=5):
    """Auto-delete a message after a short delay to keep chat clean."""
    import threading
    def _delete():
        try:
            time.sleep(delay_seconds)
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass  # Message already deleted or too old
    thread = threading.Thread(target=_delete, daemon=True)
    thread.start()

def _safe_delete_message(chat_id, message_id):
    """Try to delete a message, ignore errors."""
    try:
        bot.delete_message(chat_id, message_id)
    except Exception:
        pass

def _finish_assign_with_duration(admin_id, chat_id, target_user, collected, unauthorized_collected, days, selling_date=None):
    """Finish email assignment with a specific number of days for expiry."""
    collected = _unique_preserve_order(collected or [])
    unauthorized_collected = _unique_preserve_order(unauthorized_collected or [])
    
    expiry_date = _calc_expiry_from_days(days)
    selling_date = selling_date or today_ist().strftime(DATE_FORMAT)
    
    if not collected:
        bot.send_message(chat_id, "⚠️ No emails collected yet. Paste emails first.")
        return

    duplicates = find_duplicate_email_assignments(collected, exclude_user_id=target_user)
    if duplicates:
        user_email_state[chat_id] = {
            "action": "assign_email_confirm_duplicates",
            "target_user": target_user,
            "emails": collected,
            "unauthorized": unauthorized_collected,
            "expiry_date": expiry_date,
            "selling_date": selling_date,
            "duplicates": duplicates
        }
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("✅ Assign Anyway", callback_data="assign_duplicates_yes"),
            types.InlineKeyboardButton("❌ Cancel", callback_data="assign_duplicates_no")
        )
        safe_send_message(
            chat_id,
            format_duplicate_warning(duplicates) +
            f"\n\nSelected emails: `{len(collected)}`\nSelling date: `{selling_date}`\nExpiry date: `{expiry_date}` (+{days} days)\n\nAssign anyway?",
            reply_markup=markup,
            parse_mode="Markdown"
        )
        return

    user_email_state.pop(chat_id, None)
    
    _finish_assigning_emails(
        admin_id, chat_id, target_user, collected, expiry_date,
        unauthorized_collected, selling_date=selling_date
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("assign_done_") and "_custom_" not in call.data)
def handle_assign_done_with_duration(call):
    """Handle assign done with preset duration (1M=30d, 2M=60d, 3M=90d, 6M=180d)."""
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    try:
        parts = call.data.split("_")
        target_index = 2
        target_user = _callback_target(parts, target_index)
        duration_index = target_index + (2 if str(parts[target_index]).lower() == "web" else 1)
        days = int(parts[duration_index])
        if days <= 0:
            raise ValueError("duration must be positive")
    except Exception:
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return

    # Check authorization - super admin can manage anyone, sub-admin only their assigned users
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, target_user):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    state = user_email_state.get(call.message.chat.id, {})
    if not isinstance(state, dict) or state.get("target_user") != target_user:
        bot.answer_callback_query(call.id, "No email assignment is active for this user.", show_alert=True)
        return

    collected = _unique_preserve_order(state.get("emails") or [])
    unauthorized_collected = _unique_preserve_order(state.get("unauthorized") or [])
    
    if not collected:
        bot.answer_callback_query(call.id, "Paste emails first.", show_alert=True)
        return

    duration_label = {30: "1M", 60: "2M", 90: "3M", 180: "6M"}.get(days, f"{days}d")
    bot.answer_callback_query(call.id, f"Setting {duration_label} expiry ({days} days)...")
    
    # Update the message to show duration buttons again (in case admin wants to assign more)
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("1️⃣ 1M (30d)", callback_data=f"assign_done_{target_user}_30"),
        types.InlineKeyboardButton("2️⃣ 2M (60d)", callback_data=f"assign_done_{target_user}_60")
    )
    markup.row(
        types.InlineKeyboardButton("3️⃣ 3M (90d)", callback_data=f"assign_done_{target_user}_90"),
        types.InlineKeyboardButton("6️⃣ 6M (180d)", callback_data=f"assign_done_{target_user}_180")
    )
    markup.add(types.InlineKeyboardButton("📅 Custom Months", callback_data=f"assign_custom_{target_user}"))
    markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))
    
    try:
        bot.edit_message_reply_markup(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            reply_markup=markup
        )
    except Exception:
        pass

    _finish_assign_with_duration(
        call.from_user.id, call.message.chat.id, target_user,
        collected, unauthorized_collected, days
    )

@bot.callback_query_handler(func=lambda call: call.data.startswith("assign_custom_"))
def handle_assign_custom_duration_start(call):
    """Prompt admin to enter custom month count."""
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    try:
        target_user = _callback_target(call.data.split("_"), 2)
    except Exception:
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return

    # Check authorization - super admin can manage anyone, sub-admin only their assigned users
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, target_user):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    state = user_email_state.get(call.message.chat.id, {})
    if not isinstance(state, dict) or state.get("target_user") != target_user:
        bot.answer_callback_query(call.id, "No email assignment is active for this user.", show_alert=True)
        return

    user_email_state[call.message.chat.id]["action"] = "assign_custom_days"
    user_email_state[call.message.chat.id]["target_user"] = target_user

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data=f"manage_emails_{target_user}"))

    bot.send_message(
        call.message.chat.id,
        "📅 **CUSTOM EXPIRY DURATION**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Enter the number of **months** for expiry.\n"
        "Each month = 30 days.\n\n"
        "Examples: `1`, `2`, `3`, `6`, `12`\n\n"
        "Or send a specific number of days like `45d` or `120d`.",
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)

@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "assign_custom_days")
def handle_assign_custom_days_input(message):
    """Process custom month/days input for email assignment expiry."""
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")
    
    if not target_user:
        bot.send_message(message.chat.id, "⚠️ Session error. Please start again.")
        user_email_state.pop(message.chat.id, None)
        return

    if not message.text:
        bot.send_message(message.chat.id, "⚠️ Please enter a text value (e.g. 30d or 1).")
        return
    text = message.text.strip().lower()
    
    # Parse months or days
    days = None
    if text.endswith("d"):
        try:
            days = int(text[:-1])
        except ValueError:
            pass
    elif text.isdigit():
        months = int(text)
        if 1 <= months <= 24:
            days = months * 30

    if not days or days <= 0 or days > 720:
        bot.send_message(
            message.chat.id,
            "❌ Invalid input.\n\n"
            "Send number of months (1-24) or days like `45d`.\n"
            "Example: `3` for 3 months (90 days)"
        )
        return

    collected = _unique_preserve_order(state.get("emails") or [])
    unauthorized_collected = _unique_preserve_order(state.get("unauthorized") or [])
    
    if not collected:
        bot.send_message(message.chat.id, "⚠️ No emails collected. Paste emails first.")
        user_email_state.pop(message.chat.id, None)
        return

    months_display = days // 30 if days % 30 == 0 else f"{days/30:.1f}"
    bot.send_message(message.chat.id, f"✅ Setting expiry to {days} days ({months_display} months)...")
    
    _finish_assign_with_duration(
        message.from_user.id, message.chat.id, target_user,
        collected, unauthorized_collected, days
    )


# =============================
# EMAIL REPLACEMENT FLOW
# =============================

@bot.callback_query_handler(func=lambda call: call.data.startswith("replace_email_"))
def handle_replace_email_start(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    try:
        target_user = _callback_target(call.data.split("_"), 2)
    except Exception:
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return

    # Check authorization
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, target_user):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    assigned_emails = get_user_assigned_emails_with_expired(target_user)
    if not assigned_emails:
        bot.answer_callback_query(call.id, "This user has no assigned emails to replace.", show_alert=True)
        return

    user_email_state[call.message.chat.id] = {
        "action": "replace_email_old",
        "target_user": target_user
    }

    email_lines = []
    for email in assigned_emails[:50]:
        expiry = get_user_email_expiry(target_user, email) or "N/A"
        status = "❌ Expired" if is_user_email_expired(target_user, email) else "✅ Active"
        email_lines.append(f"▫️ `{email}` | `{expiry}` | {status}")
    if len(assigned_emails) > 50:
        email_lines.append(f"▫️ ... and {len(assigned_emails) - 50} more")

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))

    bot.edit_message_text(
        "🔄 **REPLACE EMAIL**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "This will remove the old email and add the new email with the **same expiry date**.\n\n"
        "You can use it in **two ways**:\n\n"
        "**Method 1: Single replacement**\n"
        "Send the old email now. Then I will ask for the new email.\n\n"
        "**Method 2: Bulk replacement**\n"
        "Paste lines like:\n"
        "`old@example.com new@example.com`\n"
        "`old2@example.com -> new2@example.com`\n\n"
        "📋 **Current assigned emails:**\n"
        + "\n".join(email_lines)
        + "\n\nSend old email or replacement lines now.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)

def _format_replacement_result(target_user, replaced, not_found, already_exists, unauthorized, invalid_lines):
    lines = [
        "✅ **EMAIL REPLACEMENT COMPLETE**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"User ID: `{target_user}`",
        f"Replaced: `{len(replaced)}`"
    ]

    if replaced:
        lines.append("\n🔄 **Replaced emails:**")
        for old_email, new_email, exp_date in replaced[:30]:
            lines.append(f"▫️ `{old_email}` ➡️ `{new_email}` | expiry `{exp_date}`")
        if len(replaced) > 30:
            lines.append(f"▫️ ... and {len(replaced) - 30} more")

    if not_found:
        lines.append(f"\n⚠️ **Old email not assigned:** `{len(not_found)}`")
        for email in not_found[:20]:
            lines.append(f"▫️ `{email}`")
        if len(not_found) > 20:
            lines.append(f"▫️ ... and {len(not_found) - 20} more")

    if already_exists:
        lines.append(f"\n⚠️ **New email already assigned:** `{len(already_exists)}`")
        for email in already_exists[:20]:
            lines.append(f"▫️ `{email}`")
        if len(already_exists) > 20:
            lines.append(f"▫️ ... and {len(already_exists) - 20} more")

    if unauthorized:
        lines.append(f"\n🚫 **Unauthorized / not allowed:** `{len(unauthorized)}`")
        for item in unauthorized[:20]:
            lines.append(f"▫️ `{item}`")
        if len(unauthorized) > 20:
            lines.append(f"▫️ ... and {len(unauthorized) - 20} more")

    if invalid_lines:
        lines.append(f"\n❌ **Invalid lines:** `{len(invalid_lines)}`")
        for line in invalid_lines[:10]:
            safe_line = str(line).replace('`', "'")
            lines.append(f"▫️ `{safe_line}`")
        if len(invalid_lines) > 10:
            lines.append(f"▫️ ... and {len(invalid_lines) - 10} more")

    if not replaced:
        lines.append("\nNo replacement was made.")

    return "\n".join(lines)

def process_email_replacements(admin_id, target_user, replacement_pairs):
    """
    Replace one or more target_user emails while preserving each old email's expiry date.
    Returns: replaced, not_found, already_exists, unauthorized
    """
    replaced = []
    not_found = []
    already_exists = []
    unauthorized = []

    target_email_map = _get_user_email_map(target_user)
    admin_allowed_emails = set(get_user_assigned_emails_with_expired(admin_id)) if is_sub_admin(admin_id) else None

    for old_email, new_email in replacement_pairs:
        old_email = str(old_email).strip().lower()
        new_email = str(new_email).strip().lower()
        
        if not old_email or not new_email:
            continue

        if old_email not in target_email_map:
            not_found.append(old_email)
            continue

        if is_sub_admin(admin_id):
            # Sub-admins can only replace emails they own/manage and can only add emails assigned to them by owner.
            if old_email not in admin_allowed_emails or new_email not in admin_allowed_emails:
                unauthorized.append(f"{old_email} ➡️ {new_email}")
                continue

        if new_email in target_email_map and new_email != old_email:
            already_exists.append(new_email)
            continue

        old_expiry = target_email_map[old_email]
        if replace_user_email(target_user, old_email, new_email):
            replaced.append((old_email, new_email, old_expiry))
            target_email_map = _get_user_email_map(target_user)
        else:
            not_found.append(old_email)

    return replaced, not_found, already_exists, unauthorized


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "replace_email_old")
def handle_replace_email_old_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")

    if not target_user:
        bot.send_message(message.chat.id, "⚠️ Session error. Please start again.")
        user_email_state.pop(message.chat.id, None)
        return

    bulk_pairs, invalid_lines = parse_email_replacement_pairs(message.text)
    
    # Bulk mode: each line contains old + new email.
    if bulk_pairs:
        replaced, not_found, already_exists, unauthorized = process_email_replacements(
            message.from_user.id,
            target_user,
            bulk_pairs
        )
        
        user_email_state.pop(message.chat.id, None)
        bot.send_message(
            message.chat.id,
            _format_replacement_result(target_user, replaced, not_found, already_exists, unauthorized, invalid_lines),
            parse_mode="Markdown"
        )
        
        if message.from_user.id != ADMIN_ID and replaced:
            try:
                admin_display = get_user_display_name(message.from_user.id)
                target_display = _target_display_name(target_user)
                notify_main_admin(
                    f"Sub Admin Action by `{admin_display}`:\n"
                    f"Replaced `{len(replaced)}` email(s) for user `{target_display}`.",
                    parse_mode="Markdown"
                )
            except Exception as e:
                logger.error(f"Error notifying main admin of email replacement: {e}")

        _send_user_email_management_panel(message.chat.id, target_user)
        return

    old_emails = parse_admin_emails(message.text)
    if not old_emails:
        bot.send_message(
            message.chat.id,
            "⚠️ No valid email found. Send one old email, or paste bulk lines like:\n"
            "`old@example.com new@example.com`",
            parse_mode="Markdown"
        )
        return

    if len(old_emails) > 1:
        bot.send_message(
            message.chat.id,
            "⚠️ For multiple replacements, send each old and new email on the same line:\n"
            "`old@example.com new@example.com`\n"
            "`old2@example.com new2@example.com`",
            parse_mode="Markdown"
        )
        return

    old_email = old_emails[0]
    
    if old_email not in get_user_assigned_emails_with_expired(target_user):
        bot.send_message(message.chat.id, "⚠️ This old email is not assigned to that user. Send a valid assigned email.")
        return

    if is_sub_admin(message.from_user.id) and old_email not in get_user_assigned_emails_with_expired(message.from_user.id):
        bot.send_message(message.chat.id, "🚫 You cannot replace this email because it is not assigned to you by the owner.")
        return

    old_expiry = get_user_email_expiry(target_user, old_email) or "N/A"

    user_email_state[message.chat.id] = {
        "action": "replace_email_new",
        "target_user": target_user,
        "old_email": old_email
    }

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"),
        types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
    )
    bot.send_message(
        message.chat.id,
        "📩 **SEND NEW EMAIL**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Old Email: `{old_email}`\n"
        f"Expiry to keep: `{old_expiry}`\n\n"
        "Now send the new replacement email.",
        reply_markup=markup,
        parse_mode="Markdown"
    )

@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "replace_email_new")
def handle_replace_email_new_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")
    old_email = state.get("old_email")

    if not target_user or not old_email:
        bot.send_message(message.chat.id, "⚠️ Session error. Please start again.")
        user_email_state.pop(message.chat.id, None)
        return

    new_emails = parse_admin_emails(message.text)
    if not new_emails:
        bot.send_message(message.chat.id, "⚠️ No valid new email found. Please send one valid email address.")
        return

    new_email = new_emails[0]
    
    replaced, not_found, already_exists, unauthorized = process_email_replacements(
        message.from_user.id,
        target_user,
        [(old_email, new_email)]
    )

    user_email_state.pop(message.chat.id, None)

    bot.send_message(
        message.chat.id,
        _format_replacement_result(target_user, replaced, not_found, already_exists, unauthorized, []),
        parse_mode="Markdown"
    )
    
    if message.from_user.id != ADMIN_ID and replaced:
        try:
            admin_display = get_user_display_name(message.from_user.id)
            target_display = _target_display_name(target_user)
            notify_main_admin(
                f"Sub Admin Action by `{admin_display}`:\n"
                f"Replaced `{len(replaced)}` email(s) for user `{target_display}`.",
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Error notifying main admin of email replacement: {e}")

    _send_user_email_management_panel(message.chat.id, target_user)

# ==============================================================================
# GLOBAL EMAIL REPLACEMENT (ALL BOT & WEB USERS)
# ==============================================================================

def process_global_email_replacements(admin_id, replacement_pairs, invalid_lines=None):
    """
    Replace email address(es) across ALL users (both Bot users and Web users)
    while preserving each user's unique expiry date.
    """
    from email_bot.storage import USER_EMAIL_ASSIGNMENTS
    lines = [
        "✅ **GLOBAL EMAIL REPLACEMENT COMPLETE**",
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    ]
    total_replaced = 0
    tg_updated = []   # (user_display, old_email, new_email, expiry)
    web_updated = []  # (web_display, old_email, new_email, expiry)
    not_found = []

    for old_email, new_email in replacement_pairs:
        old_email = str(old_email).strip().lower()
        new_email = str(new_email).strip().lower()
        if not old_email or not new_email or old_email == new_email:
            continue
        
        replaced_any = False
        
        # 1. Update all Telegram bot users who have this email
        for uid in list(USER_EMAIL_ASSIGNMENTS.keys()):
            user_map = USER_EMAIL_ASSIGNMENTS.get(uid) or {}
            if old_email in user_map:
                old_exp = user_map[old_email]
                if expiry.replace_user_email(uid, old_email, new_email, allow_duplicates=True):
                    disp = get_user_display_name(uid)
                    tg_updated.append((disp, old_email, new_email, old_exp))
                    total_replaced += 1
                    replaced_any = True

        # 2. Update all Web users who have this email
        all_web = storage.get_all_web_user_email_assignments()
        for web_id, w_map in list(all_web.items()):
            if old_email in w_map:
                old_exp = w_map[old_email]
                ok, _ = storage.replace_web_user_email(web_id, old_email, new_email, allow_duplicates=True)
                if ok:
                    w_disp = web_dispatch.get_web_user_display(web_id)
                    web_updated.append((w_disp, old_email, new_email, old_exp))
                    total_replaced += 1
                    replaced_any = True

        if not replaced_any:
            not_found.append(old_email)

    lines.append(f"Total Replacements: `{total_replaced}`")
    
    if tg_updated:
        lines.append("\n🤖 **Bot Users Updated:**")
        for disp, o, n, exp in tg_updated[:30]:
            lines.append(f"• {disp}: `{o}` ➡️ `{n}` | `{exp}`")
        if len(tg_updated) > 30:
            lines.append(f"• ... and {len(tg_updated) - 30} more")

    if web_updated:
        lines.append("\n🌐 **Web Users Updated:**")
        for disp, o, n, exp in web_updated[:30]:
            lines.append(f"• {disp}: `{o}` ➡️ `{n}` | `{exp}`")
        if len(web_updated) > 30:
            lines.append(f"• ... and {len(web_updated) - 30} more")

    if not_found:
        lines.append(f"\n⚠️ **Not Found on Any User:** `{len(not_found)}`")
        for em in not_found[:15]:
            lines.append(f"• `{em}`")
        if len(not_found) > 15:
            lines.append(f"• ... and {len(not_found) - 15} more")

    if invalid_lines:
        lines.append(f"\n❌ **Invalid Lines:** `{len(invalid_lines)}`")
        for il in invalid_lines[:5]:
            safe_l = str(il).replace("`", "'")
            lines.append(f"• `{safe_l}`")

    if total_replaced == 0:
        lines.append("\nNo email assignments were updated.")

    return "\n".join(lines)


@bot.callback_query_handler(func=lambda call: call.data == "admin_replace_email")
def handle_global_replace_email_start(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    user_email_state[call.message.chat.id] = {"action": "global_replace_email_old"}

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))

    bot.edit_message_text(
        "🔄 **GLOBAL EMAIL REPLACEMENT**\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "Replace an email address across **all users** (both Bot and Web users) while preserving each user's original expiry date!\n\n"
        "You can use it in **two ways**:\n\n"
        "**Method 1: Single replacement**\n"
        "Send the old email now. Then I will ask for the new email.\n\n"
        "**Method 2: Bulk replacement**\n"
        "Paste lines like:\n"
        "`old@example.com new@example.com`\n"
        "`old2@example.com -> new2@example.com`\n\n"
        "Send old email or replacement pairs now.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "global_replace_email_old")
def handle_global_replace_email_old_input(message):
    if not is_admin(message.from_user.id):
        return

    bulk_pairs, invalid_lines = parse_email_replacement_pairs(message.text)
    if bulk_pairs:
        user_email_state.pop(message.chat.id, None)
        result_text = process_global_email_replacements(message.from_user.id, bulk_pairs, invalid_lines)
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            types.InlineKeyboardButton("🔄 Replace Another", callback_data="admin_replace_email"),
            types.InlineKeyboardButton("🔙 Back to Admin", callback_data="back_to_admin")
        )
        bot.send_message(message.chat.id, result_text, reply_markup=markup, parse_mode="Markdown")
        return

    emails = parse_admin_emails(message.text)
    if not emails:
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🔙 Back to Admin", callback_data="back_to_admin"))
        bot.send_message(message.chat.id, "⚠️ No valid email found. Send old email or pairs:", reply_markup=markup)
        return

    old_email = emails[0].lower().strip()
    user_email_state[message.chat.id] = {
        "action": "global_replace_email_new",
        "old_email": old_email
    }
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data="back_to_admin"))
    bot.send_message(
        message.chat.id,
        f"🔄 **OLD EMAIL:** `{old_email}`\n\nNow send the **new replacement email**:",
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "global_replace_email_new")
def handle_global_replace_email_new_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.pop(message.chat.id, {})
    old_email = state.get("old_email")
    if not old_email:
        bot.send_message(message.chat.id, "⚠️ Session expired. Please start again.")
        return

    emails = parse_admin_emails(message.text)
    if not emails:
        user_email_state[message.chat.id] = {"action": "global_replace_email_new", "old_email": old_email}
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data="back_to_admin"))
        bot.send_message(message.chat.id, "⚠️ Invalid new email. Please send a valid replacement email address:", reply_markup=markup)
        return

    new_email = emails[0].lower().strip()
    result_text = process_global_email_replacements(message.from_user.id, [(old_email, new_email)])
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("🔄 Replace Another", callback_data="admin_replace_email"),
        types.InlineKeyboardButton("🔙 Back to Admin", callback_data="back_to_admin")
    )
    bot.send_message(message.chat.id, result_text, reply_markup=markup, parse_mode="Markdown")

# ==============================================================================
# EXPIRY / ASSIGNMENT ADMIN HANDLERS
# ==============================================================================
"""Manual expiry editor, bulk remove, email assignment, search, and bulk renewal handlers.
Loaded by email_bot.main into one shared runtime context.
"""

# =============================
# MANUAL ADMIN EXPIRY DATE EDITOR
# =============================

@bot.callback_query_handler(func=lambda call: call.data.startswith("edit_expiry_"))
def handle_edit_expiry_start(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    try:
        target_user = _callback_target(call.data.split("_"), 2)
    except Exception:
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return

    # Admin cannot edit their own expiry
    if call.from_user.id == target_user:
        bot.answer_callback_query(call.id, "You cannot edit your own expiry.", show_alert=True)
        return

    # Sub-admins must have expiry edit permission
    if not is_super_admin(call.from_user.id) and not ADMIN_CAN_EDIT_EXPIRY.get(call.from_user.id, False):
        bot.answer_callback_query(call.id, "You don't have permission to edit expiry dates.", show_alert=True)
        return

    # Check authorization
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, target_user):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    assigned_emails = get_user_assigned_emails_with_expired(target_user)
    if not assigned_emails:
        bot.answer_callback_query(call.id, "This user has no assigned emails.", show_alert=True)
        return

    user_email_state[call.message.chat.id] = {
        "action": "edit_expiry_email",
        "target_user": target_user
    }

    email_lines = []
    for email in assigned_emails[:50]:
        expiry = get_user_email_expiry(target_user, email) or "N/A"
        status = "❌ Expired" if is_user_email_expired(target_user, email) else "✅ Active"
        email_lines.append(f"▫️ `{email}` | `{expiry}` | {status}")
    if len(assigned_emails) > 50:
        email_lines.append(f"▫️ ... and {len(assigned_emails) - 50} more")

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))

    bot.edit_message_text(
        "📅 **BULK EDIT EXPIRY DATE**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "You can edit expiry in **two ways**:\n\n"
        "**Method 1: Same date for many emails**\n"
        "Send multiple emails now, separated by space/new line.\n"
        "Then I will ask for one expiry date.\n\n"
        "**Method 2: Email + date lines**\n"
        "Paste lines like:\n"
        "`email@example.com 11-06-2026`\n"
        "`email2@example.com 12-06-2026`\n\n"
        "Accepted date formats:\n"
        "`DD-MM-YYYY` or `YYYY-MM-DD`\n\n"
        f"📊 Total assigned emails: `{len(assigned_emails)}`\n"
        "I will send the full date-wise list separately so 100+ emails are visible.\n\n"
        "Send your email(s) or email-date lines now.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )

    try:
        send_full_email_list(call.message.chat.id, target_user, title="📋 Full Assigned Email List", emails=assigned_emails)
    except Exception as e:
        logger.error(f"Failed to send full expiry edit list for {target_user}: {e}")

    bot.answer_callback_query(call.id)

def _format_bulk_expiry_result(target_user, updated, not_found, invalid_lines, title="✅ EXPIRY DATES UPDATED"):
    """Build a compact result message for bulk expiry edits."""
    lines = [
        f"{title}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"User ID: `{target_user}`",
        f"Updated: `{len(updated)}`"
    ]

    if updated:
        lines.append("\n🔄 **Updated emails:**")
        for email, old_date, new_date in updated[:30]:
            lines.append(f"▫️ `{email}`: `{old_date}` ➡️ `{new_date}`")
        if len(updated) > 30:
            lines.append(f"▫️ ... and {len(updated) - 30} more")

    if not_found:
        lines.append(f"\n⚠️ **Not assigned / skipped:** `{len(not_found)}`")
        for email in not_found[:20]:
            lines.append(f"▫️ `{email}`")
        if len(not_found) > 20:
            lines.append(f"▫️ ... and {len(not_found) - 20} more")

    if invalid_lines:
        lines.append(f"\n❌ **Invalid lines:** `{len(invalid_lines)}`")
        for line in invalid_lines[:10]:
            safe_line = line.replace('`', "'")
            lines.append(f"▫️ `{safe_line}`")
        if len(invalid_lines) > 10:
            lines.append(f"▫️ ... and {len(invalid_lines) - 10} more")

    return "\n".join(lines)


def _apply_bulk_expiry_updates(target_user, expiry_updates):
    """
    expiry_updates: [(email, normalized_expiry), ...]
    Returns updated list and not_found list.
    """
    assigned_set = set(get_user_assigned_emails_with_expired(target_user))
    updated = []
    not_found = []
    seen = set()

    for email, new_date in expiry_updates:
        email = str(email).strip().lower()
        if not email or (email, new_date) in seen:
            continue
        seen.add((email, new_date))

        if email not in assigned_set:
            not_found.append(email)
            continue

        old_date = get_user_email_expiry(target_user, email) or "N/A"
        if set_user_email_expiry(target_user, email, new_date):
            updated.append((email, old_date, new_date))
        else:
            not_found.append(email)

    return updated, not_found

def _parse_renew_days_input(text):
    """Return a positive day count from inputs like 30, +30, 30 days, renew 30."""
    raw = str(text or "").strip().lower()
    match = re.fullmatch(r"(?:renew\s*)?\+?\s*(\d{1,4})(?:\s*(?:d|day|days))?", raw)
    if not match:
        return None
    days = int(match.group(1))
    if days <= 0 or days > 3650:
        return None
    return days

def _apply_bulk_expiry_day_increase(target_user, emails, days):
    """Increase each selected assigned email's current expiry by an exact number of days."""
    assigned_set = set(get_user_assigned_emails_with_expired(target_user))
    updated = []
    not_found = []
    invalid_current = []
    seen = set()

    for raw_email in emails or []:
        email = str(raw_email).strip().lower()
        if not email or email in seen:
            continue
        seen.add(email)

        if email not in assigned_set:
            not_found.append(email)
            continue

        old_date = get_user_email_expiry(target_user, email)
        if not old_date or not is_valid_expiry_date(old_date):
            invalid_current.append(email)
            continue

        try:
            new_date = add_exact_subscription_days(old_date, days)
        except Exception:
            invalid_current.append(email)
            continue

        if set_user_email_expiry(target_user, email, new_date):
            updated.append((email, old_date, new_date))
        else:
            not_found.append(email)

    return updated, not_found, invalid_current


def _format_bulk_expiry_day_increase_result(target_user, updated, not_found, invalid_current, days):
    """Build result message for renew-by-days bulk expiry edits."""
    lines = [
        "✅ EXPIRY RENEWED BY DAYS",
        "━━━━━━━━━━━━━━━━━━━━",
        f"User ID: `{target_user}`",
        f"Days added: `+{days}`",
        f"Updated: `{len(updated)}`"
    ]

    if updated:
        lines.append("\n🔄 **Renewed emails:**")
        for email, old_date, new_date in updated[:30]:
            lines.append(f"▫️ `{email}`: `{old_date}` ➡️ `{new_date}`")
        if len(updated) > 30:
            lines.append(f"▫️ ... and {len(updated) - 30} more")

    if not_found:
        lines.append(f"\n⚠️ **Not assigned / skipped:** `{len(not_found)}`")
        for email in not_found[:20]:
            lines.append(f"▫️ `{email}`")
        if len(not_found) > 20:
            lines.append(f"▫️ ... and {len(not_found) - 20} more")

    if invalid_current:
        lines.append(f"\n❌ **Invalid/missing current expiry:** `{len(invalid_current)}`")
        for email in invalid_current[:20]:
            lines.append(f"▫️ `{email}`")
        if len(invalid_current) > 20:
            lines.append(f"▫️ ... and {len(invalid_current) - 20} more")

    return "\n".join(lines)


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "edit_expiry_email")
def handle_edit_expiry_email_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")

    if not target_user:
        bot.send_message(message.chat.id, "⚠️ Session error. Please start again.")
        user_email_state.pop(message.chat.id, None)
        return

    if not message.text:
        bot.send_message(message.chat.id, "⚠️ Please send email text.")
        return
    text = message.text.strip()
    
    # Parse emails first so email-only input can correctly go to Method 1.
    # Old behavior: parse_bulk_expiry_updates() marks email-only lines as invalid,
    # so Method 1 never ran and admins saw Updated: 0 / Invalid lines.
    parsed_emails = parse_admin_emails(text)

    # Method 2: Admin pasted email + date lines, update immediately.
    # Important: run this only when at least one valid email+date pair exists.
    # Email-only lines are handled below by Method 1.
    expiry_updates, invalid_lines = parse_bulk_expiry_updates(text)
    if expiry_updates:
        updated, not_found = _apply_bulk_expiry_updates(target_user, expiry_updates)

        user_email_state.pop(message.chat.id, None)

        bot.send_message(
            message.chat.id,
            _format_bulk_expiry_result(target_user, updated, not_found, invalid_lines),
            parse_mode="Markdown"
        )

        try:
            if updated and message.from_user.id != ADMIN_ID:
                admin_display = get_user_display_name(message.from_user.id)
                target_display = _target_display_name(target_user)
                notify_main_admin(
                    f"📝 Bulk Expiry Edited by {admin_display}\n"
                    f"Target User: {target_display} ({target_user})\n"
                    f"Updated: {len(updated)}\n"
                    f"Skipped: {len(not_found)}"
                )
        except Exception as e:
            logger.error(f"Failed to notify admin about bulk expiry edit: {e}")

        _send_user_email_management_panel(message.chat.id, target_user)
        return


    # Method 1: Admin pasted only emails; ask for one shared expiry date.
    if not parsed_emails:
        bot.send_message(
            message.chat.id,
            "⚠️ No valid emails found.\n\n"
            "Send emails only, or paste lines like:\n"
            "`email@example.com 11-06-2026`",
            parse_mode="Markdown"
        )
        return

    assigned_set = set(get_user_assigned_emails_with_expired(target_user))
    valid_emails = []
    not_found = []

    for email in parsed_emails:
        email = email.lower()
        if email in assigned_set:
            if email not in valid_emails:
                valid_emails.append(email)
        else:
            not_found.append(email)

    if not valid_emails:
        bot.send_message(
            message.chat.id,
            "⚠️ None of these emails are assigned to that user.\n\n"
            "Please send valid assigned email(s)."
        )
        return

    user_email_state[message.chat.id] = {
        "action": "edit_expiry_date",
        "target_user": target_user,
        "emails": valid_emails,
        "not_found": not_found
    }

    preview = "\n".join([f"▫️ `{email}`" for email in valid_emails[:30]])
    if len(valid_emails) > 30:
        preview += f"\n▫️ ... and {len(valid_emails) - 30} more"

    extra = ""
    if not_found:
        extra = f"\n\n⚠️ Skipped `{len(not_found)}` email(s) because they are not assigned to this user."

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"),
        types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
    )
    bot.send_message(
        message.chat.id,
        "📅 **NEW SHARED EXPIRY DATE**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Emails selected: `{len(valid_emails)}`\n"
        f"{preview}"
        f"{extra}\n\n"
        "Send me a digit to increase Days.\n"
        "1 day = 1, 30 days = 30, etc.\n\n"
        "Send the new expiration date now.\n"
        "Accepted formats: `DD-MM-YYYY` or `YYYY-MM-DD`",
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "edit_expiry_date")
def handle_edit_expiry_date_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")
    emails_to_edit = state.get("emails") or []
    if not message.text:
        bot.send_message(message.chat.id, "⚠️ Please send date or day count text.")
        return
    new_date_input = message.text.strip()
    new_date = normalize_expiry_date(new_date_input)

    if not target_user or not emails_to_edit:
        bot.send_message(message.chat.id, "⚠️ Session error. Please start again.")
        user_email_state.pop(message.chat.id, None)
        return

    renew_days = _parse_renew_days_input(new_date_input)
    if renew_days is not None:
        updated, not_found, invalid_current = _apply_bulk_expiry_day_increase(target_user, emails_to_edit, renew_days)
        previous_not_found = state.get("not_found") or []
        for email in previous_not_found:
            if email not in not_found:
                not_found.append(email)

        user_email_state.pop(message.chat.id, None)
        bot.send_message(
            message.chat.id,
            _format_bulk_expiry_day_increase_result(target_user, updated, not_found, invalid_current, renew_days),
            parse_mode="Markdown"
        )
        try:
            if updated and message.from_user.id != ADMIN_ID:
                admin_display = get_user_display_name(message.from_user.id)
                target_display = _target_display_name(target_user)
                notify_main_admin(
                    f"📝 Bulk Expiry Renewed by {admin_display}\n"
                    f"Target User: {target_display} ({target_user})\n"
                    f"Days Added: +{renew_days}\n"
                    f"Updated: {len(updated)}\n"
                    f"Skipped: {len(not_found) + len(invalid_current)}"
                )
        except Exception as e:
            logger.error(f"Failed to notify admin about bulk expiry renew-by-days: {e}")

        _send_user_email_management_panel(message.chat.id, target_user)
        return

    if not new_date:
        # Allow admins to keep sending more email chunks before the final date.
        more_emails = parse_admin_emails(new_date_input)
        if more_emails:
            assigned_set = set(get_user_assigned_emails_with_expired(target_user))
            valid_more = []
            not_found_more = []
            for email in more_emails:
                email = email.lower()
                if email in assigned_set and email not in emails_to_edit and email not in valid_more:
                    valid_more.append(email)
                elif email not in assigned_set:
                    not_found_more.append(email)
            
            emails_to_edit = _unique_preserve_order(emails_to_edit + valid_more)
            previous_not_found = _unique_preserve_order((state.get("not_found") or []) + not_found_more)
            
            user_email_state[message.chat.id] = {
                "action": "edit_expiry_date",
                "target_user": target_user,
                "emails": emails_to_edit,
                "not_found": previous_not_found
            }

            bot.send_message(
                message.chat.id,
                "➕ **MORE EMAILS ADDED**\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"Selected emails now: `{len(emails_to_edit)}`\n"
                f"Skipped/not assigned so far: `{len(previous_not_found)}`\n\n"
                "Send more emails if needed, or send the final expiry date now.\n"
                "Example: `11-06-2026` or `2026-06-11`",
                parse_mode="Markdown"
            )
            return

        bot.send_message(
            message.chat.id,
            "⚠️ Invalid date format.\n\n"
            "Send more emails, or send date like `11-06-2026` or `2026-06-11`.",
            parse_mode="Markdown"
        )
        return

    expiry_updates = [(email, new_date) for email in emails_to_edit]
    updated, not_found = _apply_bulk_expiry_updates(target_user, expiry_updates)

    # Include emails skipped during the previous step too.
    previous_not_found = state.get("not_found") or []
    for email in previous_not_found:
        if email not in not_found:
            not_found.append(email)

    user_email_state.pop(message.chat.id, None)

    bot.send_message(
        message.chat.id,
        _format_bulk_expiry_result(target_user, updated, not_found, []),
        parse_mode="Markdown"
    )

    try:
        if updated and message.from_user.id != ADMIN_ID:
            admin_display = get_user_display_name(message.from_user.id)
            target_display = _target_display_name(target_user)
            notify_main_admin(
                f"📝 Bulk Expiry Edited by {admin_display}\n"
                f"Target User: {target_display} ({target_user})\n"
                f"New Date: {new_date}\n"
                f"Updated: {len(updated)}\n"
                f"Skipped: {len(not_found)}"
            )
    except Exception as e:
        logger.error(f"Failed to notify admin about bulk expiry edit: {e}")

    _send_user_email_management_panel(message.chat.id, target_user)


@bot.callback_query_handler(func=lambda call: call.data.startswith("bulk_remove_emails_"))
def handle_bulk_remove_emails(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return
        
    user_id = _callback_target(call.data.split("_"), 3)
    
    # Security check - super admin can manage anyone, sub-admin only their assigned users
    if is_super_admin(call.from_user.id):
        if not _target_exists(user_id):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, user_id):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    user_email_state[call.message.chat.id] = {"action": "bulk_remove_emails", "target_user": user_id}
    
    assigned_emails = get_user_assigned_emails_with_expired(user_id)
    
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{user_id}"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"🗑️ **BULK EMAIL REMOVAL** 🗑️\n"
                 f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                 f"Current assigned emails: {len(assigned_emails)}\n\n"
                 f"Please enter the email addresses to remove (separated by space, comma, or new line):\n"
                 f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            reply_markup=markup
        )
    except Exception:
        pass


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "bulk_remove_emails")
def handle_bulk_email_removal_input(message):
    if not is_admin(message.from_user.id):
        return
        
    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")
    
    if not target_user:
        bot.send_message(message.chat.id, "❌ Error: No target user specified. Please start over.")
        if message.chat.id in user_email_state:
            del user_email_state[message.chat.id]
        return
        
    if not message.text:
        bot.send_message(message.chat.id, "⚠️ Please send email text.")
        return
    email_input = message.text.strip()
    emails_to_remove_raw = parse_admin_emails(email_input)
    
    if not emails_to_remove_raw:
        bot.send_message(message.chat.id, "❌ No valid emails found. Please enter at least one valid email address.")
        return

    emails_to_remove = []
    unauthorized_emails = []

    # If the action is performed by a sub admin, filter the emails.
    if is_sub_admin(message.from_user.id):
        sub_admin_emails = get_user_assigned_emails(message.from_user.id)
        for email in emails_to_remove_raw:
            if email in sub_admin_emails:
                emails_to_remove.append(email)
            else:
                unauthorized_emails.append(email)
    else: # Super admin can remove any email
        emails_to_remove = emails_to_remove_raw

    removed_count = 0
    not_found_count = 0
    removed_emails = []
    
    for email in emails_to_remove:
        if remove_email_from_user(target_user, email):
            removed_count += 1
            removed_emails.append(email)
        else:
            not_found_count += 1
            
    summary_message = []

    if removed_count > 0:
        removed_list = "\n".join([f"▫️ `{email}`" for email in removed_emails[:10]])
        if removed_count > 10:
            removed_list += f"\n▫️ ... and {removed_count - 10} more emails"
        summary_message.append(f"✅ Successfully removed {removed_count} email(s):\n{removed_list}")
        
    if not_found_count > 0:
        summary_message.append(f"⚠️ {not_found_count} email(s) were not assigned to this user or were invalid.")

    if unauthorized_emails:
        unauthorized_list_str = "\n".join([f"▫️ `{email}`" for email in unauthorized_emails[:5]])
        if len(unauthorized_emails) > 5:
            unauthorized_list_str += f"\n▫️ ... and {len(unauthorized_emails) - 5} more"
        summary_message.append(f"🚫 Could not remove {len(unauthorized_emails)} email(s) as you do not have permission for them:\n{unauthorized_list_str}")
        
    if not summary_message:
        summary_message.append("No changes were made.")

    bot.send_message(message.chat.id, "\n".join(summary_message), parse_mode="Markdown")
    
    # Notify Main Admin
    if message.from_user.id != ADMIN_ID and removed_count > 0:
        try:
            admin_display = get_user_display_name(message.from_user.id)
            target_display = _target_display_name(target_user)
            notify_main_admin(
                f"Sub Admin Action by `{admin_display}`:\n"
                f"Removed `{removed_count}` email(s) from user `{target_display}`.",
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Error notifying main admin of email removal: {e}")

    if message.chat.id in user_email_state:
        del user_email_state[message.chat.id]
        
    _send_user_email_management_panel(message.chat.id, target_user)


def _unique_preserve_order(items):
    seen = set()
    output = []
    for item in items or []:
        cleaned = str(item).strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            output.append(cleaned)
    return output

def _authorize_emails_for_assignment(admin_id, emails):
    """Apply sub-admin ownership rule while preserving all super-admin input."""
    emails = _unique_preserve_order(emails)
    if is_sub_admin(admin_id):
        allowed = set(get_user_assigned_emails_with_expired(admin_id))
        authorized = [email for email in emails if email in allowed]
        unauthorized = [email for email in emails if email not in allowed]
        return authorized, unauthorized
    return emails, []

def _confirm_or_finish_default_email_assignment(admin_id, chat_id, target_user, collected, unauthorized_collected=None):
    """Finish assignment using today's selling date and today + 30 days expiry after admin clicks done."""
    collected = _unique_preserve_order(collected or [])
    unauthorized_collected = _unique_preserve_order(unauthorized_collected or [])
    expiry_date = default_expiry_str()
    selling_date = today_ist().strftime(DATE_FORMAT)

    if not collected:
        markup_collect = types.InlineKeyboardMarkup()
        markup_collect.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))
        bot.send_message(
            chat_id,
            "⚠️ No emails collected yet. Paste emails first, then click ✅ All Emails Done.",
            reply_markup=markup_collect
        )
        return

    duplicates = find_duplicate_email_assignments(collected, exclude_user_id=target_user)
    if duplicates:
        user_email_state[chat_id] = {
            "action": "assign_email_confirm_duplicates",
            "target_user": target_user,
            "emails": collected,
            "unauthorized": unauthorized_collected,
            "expiry_date": expiry_date,
            "selling_date": selling_date,
            "duplicates": duplicates
        }
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.add(
            types.InlineKeyboardButton("✅ Assign Anyway", callback_data="assign_duplicates_yes"),
            types.InlineKeyboardButton("❌ Cancel", callback_data="assign_duplicates_no")
        )
        safe_send_message(
            chat_id,
            format_duplicate_warning(duplicates) +
            f"\n\nSelected emails: `{len(collected)}`\nSelling date: `{selling_date}`\nExpiry date: `{expiry_date}` (today + 30 days)\n\nAssign anyway?",
            reply_markup=markup,
            parse_mode="Markdown"
        )
        return

    user_email_state.pop(chat_id, None)

    _finish_assigning_emails(
        admin_id,
        chat_id,
        target_user,
        collected,
        expiry_date,
        unauthorized_collected,
        selling_date=selling_date
    )


def _finish_assigning_dated_emails(admin_id, chat_id, target_user, assignments, unauthorized_emails=None, invalid_lines=None, notify_duplicates=None):
    """Assign email/date pairs in one batch and send a complete result summary."""
    assignments = list(assignments or [])
    unauthorized_emails = _unique_preserve_order(unauthorized_emails or [])
    invalid_lines = list(invalid_lines or [])

    added, already, invalid_assignments = assign_emails_to_user_bulk(
        target_user, assignments, allow_duplicates=bool(notify_duplicates)
    )

    lines = [
        "✅ **DATED EMAIL ASSIGNMENT COMPLETE**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Added: `{len(added)}`",
        f"Already assigned/skipped: `{len(already)}`",
    ]

    if added:
        for email, expiry_date in added[:30]:
            lines.append(f"▫️ `{email}` ➡️ `{expiry_date}`")
        if len(added) > 30:
            lines.append(f"▫️ ... and {len(added) - 30} more")

    if notify_duplicates:
        lines.append("\n" + format_duplicate_warning(notify_duplicates, max_items=10))

    if unauthorized_emails:
        lines.append(f"\n🚫 Unauthorized/skipped: `{len(unauthorized_emails)}`")

    total_invalid = len(invalid_lines) + len(invalid_assignments)
    if total_invalid:
        lines.append(f"\n❌ Invalid entries: `{total_invalid}`")

    safe_send_message(chat_id, "\n".join(lines), parse_mode="Markdown")

    if added:
        try:
            email_list = "\n".join(f"▫️ `{email}` ➡️ `{expiry}`" for email, expiry in added[:25])
            if len(added) > 25:
                email_list += f"\n▫️ ... and {len(added) - 25} more emails"

            _target_notify(
                target_user,
                f"📥 You have been assigned {len(added)} new email(s):\n\n"
                f"{email_list}\n\n"
                f"{format_user_email_expiry_summary(target_user)}\n\n"
                "Use /accounts to see your emails in date-wise order.",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Could not notify user {target_user} of dated email assignments: {e}")
            bot.send_message(chat_id, f"⚠️ Could not send notification to user {target_user}. Please inform them manually.")

    if admin_id != ADMIN_ID and added:
        try:
            admin_display = get_user_display_name(admin_id)
            target_display = _target_display_name(target_user)
            notify_main_admin(
                f"Sub Admin Action by `{admin_display}`:\n"
                f"Assigned `{len(added)}` dated email(s) to user `{target_display}`.\n\n"
                f"{format_user_email_expiry_summary(target_user)}",
                parse_mode="Markdown",
            )
        except Exception as e:
            logger.error(f"Error notifying main admin of dated email assignment: {e}")

    _send_user_email_management_panel(chat_id, target_user)


def _finish_assigning_emails(admin_id, chat_id, target_user, emails, expiry_date, unauthorized_emails=None, notify_duplicates=None, selling_date=None):
    """Assign collected emails with one shared expiry date and send summary."""
    emails = _unique_preserve_order(emails)
    unauthorized_emails = _unique_preserve_order(unauthorized_emails or [])
    expiry_date = normalize_expiry_date(expiry_date)

    if not emails:
        bot.send_message(chat_id, "⚠️ No valid authorized emails to assign.")
        return

    if not expiry_date:
        bot.send_message(chat_id, "⚠️ Invalid expiry date. Send date like `11-06-2026` or `2026-06-11`.", parse_mode="Markdown")
        return

    selling_date = normalize_expiry_date(selling_date) or today_ist().strftime(DATE_FORMAT)

    added_pairs, already_target, invalid_assignments = assign_emails_to_user_bulk(
        target_user,
        [(email, expiry_date) for email in emails],
        allow_duplicates=bool(notify_duplicates),
    )
    added = [email for email, _expiry in added_pairs]

    if invalid_assignments:
        unauthorized_emails = _unique_preserve_order(unauthorized_emails + invalid_assignments)

    summary = [
        "✅ **EMAIL ASSIGNMENT COMPLETE**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"User ID: `{target_user}`",
        f"Selling Date: `{selling_date}`",
        f"Expiry Date: `{expiry_date}`",
        f"Added: `{len(added)}`",
        f"Already assigned/skipped: `{len(already_target)}`"
    ]

    if added:
        summary.append("\n📥 **Added emails:**")
        for email in added[:30]:
            summary.append(f"▫️ `{email}`")
        if len(added) > 30:
            summary.append(f"▫️ ... and {len(added) - 30} more")

    if notify_duplicates:
        summary.append("\n" + format_duplicate_warning(notify_duplicates, max_items=10))

    if unauthorized_emails:
        summary.append(f"\n🚫 **Unauthorized / skipped:** `{len(unauthorized_emails)}`")
        for email in unauthorized_emails[:15]:
            summary.append(f"▫️ `{email}`")
        if len(unauthorized_emails) > 15:
            summary.append(f"▫️ ... and {len(unauthorized_emails) - 15} more")

    safe_send_message(chat_id, "\n".join(summary), parse_mode="Markdown")

    if added:
        try:
            email_list_str = "\n".join([f"▫️ `{email}` ➡️ `{expiry_date}`" for email in added[:25]])
            if len(added) > 25:
                email_list_str += f"\n▫️ ... and {len(added) - 25} more emails"

            _target_notify(
                target_user,
                f"📥 You have been assigned {len(added)} new email(s):\n"
                f"📆 Selling Date: `{selling_date}`\n"
                f"⏳ Expiry Date: `{expiry_date}`\n\n"
                f"{email_list_str}\n\n"
                f"{format_user_email_expiry_summary(target_user)}\n\n"
                f"Use /accounts to see your emails in date-wise order.",
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Could not notify user {target_user} of new emails: {str(e)}")
            bot.send_message(chat_id, f"⚠️ Could not send notification to user {target_user}. Please inform them manually.")

    if admin_id != ADMIN_ID and added:
        try:
            admin_display = get_user_display_name(admin_id)
            target_display = _target_display_name(target_user)
            notify_main_admin(
                f"Sub Admin Action by `{admin_display}`:\n"
                f"Assigned `{len(added)}` email(s) to user `{target_display}`.\n"
                f"Selling date: `{selling_date}` | Expiry: `{expiry_date}`.\n\n"
                f"{format_user_email_expiry_summary(target_user)}",
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Error notifying main admin of email assignment: {e}")

    _send_user_email_management_panel(chat_id, target_user)


@bot.callback_query_handler(func=lambda call: call.data.startswith("assign_emails_done_"))
def handle_assign_emails_done(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    try:
        target_user = _callback_target(call.data.split("_"), 3)
    except Exception:
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return

    # Check authorization
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, target_user):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    state = user_email_state.get(call.message.chat.id, {})
    if not isinstance(state, dict) or state.get("target_user") != target_user:
        bot.answer_callback_query(call.id, "No email assignment is active for this user.", show_alert=True)
        return

    collected = _unique_preserve_order(state.get("emails") or [])
    unauthorized_collected = _unique_preserve_order(state.get("unauthorized") or [])

    if not collected:
        bot.answer_callback_query(call.id, "Paste emails first.", show_alert=True)
        return

    bot.answer_callback_query(call.id, "Setting 30-day expiry...")

    _confirm_or_finish_default_email_assignment(
        call.from_user.id,
        call.message.chat.id,
        target_user,
        collected,
        unauthorized_collected
    )

@bot.callback_query_handler(func=lambda call: call.data == "assign_duplicates_yes")
def handle_assign_duplicates_yes(call):
    state = user_email_state.get(call.message.chat.id, {})
    if not is_admin(call.from_user.id) or state.get("action") != "assign_email_confirm_duplicates":
        bot.answer_callback_query(call.id, "No pending duplicate assignment.", show_alert=True)
        return

    target_user = state.get("target_user")
    if not _target_allowed(call.from_user.id, target_user):
        bot.answer_callback_query(call.id, "🔒 You are not authorized to manage this user.", show_alert=True)
        return

    bot.answer_callback_query(call.id, "Assigning anyway...")
    user_email_state.pop(call.message.chat.id, None)

    if state.get("dated_assignments"):
        _finish_assigning_dated_emails(
            call.from_user.id,
            call.message.chat.id,
            target_user,
            state.get("dated_assignments") or [],
            state.get("unauthorized") or [],
            state.get("invalid_lines") or [],
            notify_duplicates=state.get("duplicates") or {},
        )
        return

    _finish_assigning_emails(
        call.from_user.id,
        call.message.chat.id,
        target_user,
        state.get("emails") or [],
        state.get("expiry_date"),
        state.get("unauthorized") or [],
        notify_duplicates=state.get("duplicates") or {},
        selling_date=state.get("selling_date")
    )


@bot.callback_query_handler(func=lambda call: call.data == "assign_duplicates_no")
def handle_assign_duplicates_no(call):
    state = user_email_state.get(call.message.chat.id, {})
    target_user = state.get("target_user")

    user_email_state.pop(call.message.chat.id, None)
    bot.answer_callback_query(call.id, "Cancelled")
    bot.send_message(call.message.chat.id, "❌ Assignment cancelled. No duplicate emails were added.")

    if target_user:
        _send_user_email_management_panel(call.message.chat.id, target_user)


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") in ("assign_email", "assign_email_collect"))
def handle_email_assignment_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")

    if not target_user:
        msg = bot.send_message(message.chat.id, "❌ Error: No target user specified. Please start over.")
        _auto_delete_message(message.chat.id, msg.message_id, 8)
        user_email_state.pop(message.chat.id, None)
        return

    text = (message.text or "").strip()
    if not text:
        msg = bot.send_message(message.chat.id, "⚠️ Empty message. Paste emails first, then click ✅ All Emails Done.")
        _auto_delete_message(message.chat.id, msg.message_id, 8)
        return

    # If admin sends a date after collecting emails, finalize the whole collected list.
    maybe_date = normalize_expiry_date(text)
    collected = _unique_preserve_order(state.get("emails") or [])
    unauthorized_collected = _unique_preserve_order(state.get("unauthorized") or [])

    if maybe_date and collected:
        duplicates = find_duplicate_email_assignments(collected, exclude_user_id=target_user)
        if duplicates:
            user_email_state[message.chat.id] = {
                "action": "assign_email_confirm_duplicates",
                "target_user": target_user,
                "emails": collected,
                "unauthorized": unauthorized_collected,
                "expiry_date": maybe_date,
                "duplicates": duplicates
            }
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✅ Assign Anyway", callback_data="assign_duplicates_yes"),
                types.InlineKeyboardButton("❌ Cancel", callback_data="assign_duplicates_no")
            )
            bot.send_message(
                message.chat.id,
                format_duplicate_warning(duplicates) +
                f"\n\nSelected emails: `{len(collected)}`\nExpiry date: `{maybe_date}`\n\nAssign anyway?",
                reply_markup=markup,
                parse_mode="Markdown"
            )
            return

        user_email_state.pop(message.chat.id, None)
        _finish_assigning_emails(
            message.from_user.id,
            message.chat.id,
            target_user,
            collected,
            maybe_date,
            unauthorized_collected
        )
        return

    # Support direct email+date lines, assigned immediately with their own dates.
    expiry_updates, invalid_lines = parse_bulk_expiry_updates(text)
    if expiry_updates:
        dated_emails = [email for email, _date in expiry_updates]
        authorized_dated, unauthorized_dated = _authorize_emails_for_assignment(message.from_user.id, dated_emails)
        authorized_set = set(authorized_dated)

        authorized_updates = [
            (email, expiry_date)
            for email, expiry_date in expiry_updates
            if email in authorized_set
        ]

        duplicates = find_duplicate_email_assignments(authorized_dated, exclude_user_id=target_user)

        if duplicates:
            user_email_state[message.chat.id] = {
                "action": "assign_email_confirm_duplicates",
                "target_user": target_user,
                "dated_assignments": authorized_updates,
                "unauthorized": unauthorized_dated,
                "invalid_lines": invalid_lines,
                "duplicates": duplicates,
            }
            markup = types.InlineKeyboardMarkup(row_width=2)
            markup.add(
                types.InlineKeyboardButton("✅ Assign Anyway", callback_data="assign_duplicates_yes"),
                types.InlineKeyboardButton("❌ Cancel", callback_data="assign_duplicates_no"),
            )
            safe_send_message(
                message.chat.id,
                format_duplicate_warning(duplicates)
                + f"\n\nSelected emails: `{len(authorized_updates)}`\nAssign anyway?",
                reply_markup=markup,
                parse_mode="Markdown",
            )
            return

        user_email_state.pop(message.chat.id, None)

        _finish_assigning_dated_emails(
            message.from_user.id,
            message.chat.id,
            target_user,
            authorized_updates,
            unauthorized_dated,
            invalid_lines,
        )
        return

    parsed_emails = parse_admin_emails(text)

    if not parsed_emails:
        bot.send_message(
            message.chat.id,
            "⚠️ No valid emails found.\n\nPaste emails, then click ✅ All Emails Done to set today as selling date and expiry after 30 days.",
            parse_mode="Markdown"
        )
        return

    authorized, unauthorized = _authorize_emails_for_assignment(message.from_user.id, parsed_emails)

    collected = _unique_preserve_order(collected + authorized)
    unauthorized_collected = _unique_preserve_order(unauthorized_collected + unauthorized)

    user_email_state[message.chat.id] = {
        "action": "assign_email_collect",
        "target_user": target_user,
        "emails": collected,
        "unauthorized": unauthorized_collected
    }

    preview = "\n".join([f"▫️ `{email}`" for email in collected[-15:]])
    extra = ""
    if unauthorized:
        extra = f"\n\n🚫 Skipped `{len(unauthorized)}` unauthorized email(s) from this message."

    sale_date = today_ist().strftime(DATE_FORMAT)
    expiry_date = default_expiry_str()

    done_markup = types.InlineKeyboardMarkup(row_width=2)
    done_markup.row(
        types.InlineKeyboardButton("1️⃣ 1M (30d)", callback_data=f"assign_done_{target_user}_30"),
        types.InlineKeyboardButton("2️⃣ 2M (60d)", callback_data=f"assign_done_{target_user}_60")
    )
    done_markup.row(
        types.InlineKeyboardButton("3️⃣ 3M (90d)", callback_data=f"assign_done_{target_user}_90"),
        types.InlineKeyboardButton("6️⃣ 6M (180d)", callback_data=f"assign_done_{target_user}_180")
    )
    done_markup.add(types.InlineKeyboardButton("📅 Custom Months", callback_data=f"assign_custom_{target_user}"))
    done_markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))

    try:
        # Auto-delete the previous "paste emails" prompt message
        bot.delete_message(message.chat.id, message.message_id)
    except Exception:
        pass

    bot.send_message(
        message.chat.id,
        "✅ **EMAILS COLLECTED**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Total collected: `{len(collected)}`\n"
        f"Latest added:\n{preview if preview else 'None'}"
        f"{extra}\n\n"
        "Send more emails if needed. When complete, choose an expiry duration below.\n\n"
        f"📆 Selling Date: `{sale_date}`\n"
        f"⏳ Default Expiry: `{expiry_date}` (30 days)",
        reply_markup=done_markup,
        parse_mode="Markdown"
    )


# =============================
# SEARCH + BULK RENEWAL FLOWS
# =============================

@bot.callback_query_handler(func=lambda call: call.data in ("search_email_user", "search_email_user_from_users"))
def handle_global_email_user_search_start(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    source = "users" if call.data == "search_email_user_from_users" else "emails"

    user_email_state[call.message.chat.id] = {"action": "global_email_user_search", "source": source}

    back_callback = "admin_users" if source == "users" else "admin_emails"
    back_label = "🔙 Back to User Management" if source == "users" else "🔙 Back to Email Management"
    
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton(back_label, callback_data=back_callback))

    bot.edit_message_text(
        "🔍 **SEARCH EMAIL / USER**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send an email, part of an email, user name, or user ID to search.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)

@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "global_email_user_search")
def handle_global_email_user_search_input(message):
    if not is_admin(message.from_user.id):
        return

    query = (message.text or "").strip().lower()
    if not query:
        bot.send_message(message.chat.id, "⚠️ Send a valid search text.")
        return

    manageable_users = get_manageable_users(message.from_user.id, include_self=True)
    matches = []

    for uid in manageable_users:
        if uid == ADMIN_ID and not is_super_admin(message.from_user.id):
            continue

        display = get_user_display_name(uid)
        email_matches = [email for email in get_user_assigned_emails_with_expired(uid) if query in email.lower()]
        
        user_match = query in str(uid).lower() or query in str(display).lower()

        if user_match or email_matches:
            matches.append((uid, display, email_matches))

    if is_super_admin(message.from_user.id):
        all_web = storage.get_all_web_user_email_assignments()
        for wid, email_dict in all_web.items():
            web_target = f"web_{wid}"
            wu = storage.get_web_user_by_id(wid)
            display = web_dispatch.get_web_user_display(wid)
            web_id_str = storage.format_web_user_id(wid).lower()
            u_name = (wu.get('username') or '').lower() if wu else ''

            email_matches = [email for email in email_dict.keys() if query in email.lower()]
            user_match = query in web_target or query in web_id_str or query in u_name or query in display.lower()

            if user_match or email_matches:
                matches.append((web_target, f"🌐 {display}", email_matches))

    state = user_email_state.get(message.chat.id, {})
    source = state.get("source") if isinstance(state, dict) else "emails"
    
    back_callback = "admin_users" if source == "users" else "admin_emails"
    back_label = "🔙 User Management" if source == "users" else "🔙 Email Management"

    user_email_state.pop(message.chat.id, None)

    if not matches:
        markup_no = types.InlineKeyboardMarkup()
        markup_no.add(types.InlineKeyboardButton(back_label, callback_data=back_callback))
        bot.send_message(message.chat.id, f"❌ No result found for `{query}`.", reply_markup=markup_no, parse_mode="Markdown")
        return

    lines = [
        "🔍 **SEARCH RESULTS**",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Query: `{query}`",
        f"Matched users: `{len(matches)}`"
    ]

    markup = types.InlineKeyboardMarkup()

    for uid, display, email_matches in matches[:25]:
        counts = get_user_email_counts(uid)
        lines.append(f"\n👤 `{display}` ({uid}) | 📋 {counts['all']} | ❌ {counts['expired']} | ⏳ {counts['tomorrow']}")

        if email_matches:
            grouped_match_lines = format_email_lines_grouped_by_date(
                uid,
                sort_user_emails_by_expiry(uid, email_matches)[:10],
                markdown=True,
                include_status=True,
                numbered=False
            )
            lines.extend(grouped_match_lines)
            if len(email_matches) > 10:
                lines.append(f"▫️ ... and {len(email_matches) - 10} more matching emails")
        
        markup.add(types.InlineKeyboardButton(f"Manage {display}", callback_data=f"manage_emails_{uid}"))

    if len(matches) > 25:
        lines.append(f"\n... and {len(matches) - 25} more users. Narrow your search to see them.")

    markup.add(types.InlineKeyboardButton(back_label, callback_data=back_callback))

    result_chunks = chunk_lines(lines, max_chars=3400)
    for idx, chunk in enumerate(result_chunks):
        bot.send_message(
            message.chat.id,
            chunk,
            reply_markup=markup if idx == len(result_chunks) - 1 else None,
            parse_mode="Markdown"
        )


@bot.callback_query_handler(func=lambda call: call.data.startswith("search_user_emails_"))
def handle_user_email_search_start(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    try:
        target_user = _callback_target(call.data.split("_"), 3)
    except Exception:
        bot.answer_callback_query(call.id, "Invalid user.", show_alert=True)
        return

    if not _target_allowed(call.from_user.id, target_user):
        bot.answer_callback_query(call.id, "🔒 You are not authorized to manage this user.", show_alert=True)
        return

    user_email_state[call.message.chat.id] = {"action": "search_user_emails", "target_user": target_user}

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))

    bot.edit_message_text(
        "🔍 **SEARCH THIS USER'S EMAILS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send email text to search inside this user's assigned emails.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)

@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "search_user_emails")
def handle_user_email_search_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")
    query = (message.text or "").strip().lower()

    if not target_user or not query:
        bot.send_message(message.chat.id, "⚠️ Search session error. Please start again.")
        user_email_state.pop(message.chat.id, None)
        return

    matched = filter_user_emails(target_user, search_query=query)

    user_email_state.pop(message.chat.id, None)

    if not matched:
        bot.send_message(message.chat.id, f"❌ No email found for `{query}`.", parse_mode="Markdown")
        _send_user_email_management_panel(message.chat.id, target_user)
        return

    send_full_email_list(message.chat.id, target_user, title=f"🔍 Search Result: {query}", emails=matched)

    _send_user_email_management_panel(message.chat.id, target_user)


def renew_specific_emails_for_user(user_id, emails, days=DEFAULT_EXPIRY_DAYS, admin_user_id=None, action="bulk_renew"):
    """Renew selected emails. Extends strictly from their current expiry, even if expired."""
    renewed = []
    skipped = []

    for email in _unique_preserve_order(emails):
        current_expiry = get_user_email_expiry(user_id, email)
        if not current_expiry or not is_valid_expiry_date(current_expiry):
            skipped.append(f"▫️ `{email}`: invalid/missing expiry")
            continue

        try:
            current_date = parse_expiry_date(current_expiry)
            
            # 🛑 FIX: Strictly add days to the old date, ignoring 'today' entirely
            new_expiry = (current_date + timedelta(days=days)).strftime(DATE_FORMAT)
            
        except Exception:
            skipped.append(f"▫️ `{email}`: invalid date")
            continue

        if set_user_email_expiry(user_id, email, new_expiry):
            try:
                if not (isinstance(user_id, str) and user_id.startswith("web_")):
                    record_email_renewal_history(user_id, email, current_expiry, new_expiry, action=action, changed_by=admin_user_id)
            except Exception:
                pass
            renewed.append((email, current_expiry, new_expiry))
        else:
            skipped.append(f"▫️ `{email}`: could not update")

    return renewed, skipped

def _send_bulk_renew_result(chat_id, target_user, renewed, skipped, title="✅ BULK RENEWAL DONE", admin_id=None):
    user_display = _target_display_name(target_user)

    lines = [
        title,
        "━━━━━━━━━━━━━━━━━━━━",
        f"User: `{user_display}` ({target_user})",
        f"Renewed: `{len(renewed)}`",
        f"Skipped: `{len(skipped)}`"
    ]

    if renewed:
        lines.append("\n🔄 **Renewed emails:**")
        for email, old_date, new_date in renewed[:40]:
            lines.append(f"▫️ `{email}`: `{old_date}` ➡️ `{new_date}`")
        if len(renewed) > 40:
            lines.append(f"▫️ ... and {len(renewed) - 40} more")

    if skipped:
        lines.append("\n⚠️ **Skipped:**")
        lines.extend(skipped[:25])
        if len(skipped) > 25:
            lines.append(f"▫️ ... and {len(skipped) - 25} more")

    for chunk in chunk_lines(lines, max_chars=3400):
        bot.send_message(chat_id, chunk, parse_mode="Markdown")

    if renewed:
        try:
            _target_notify(
                target_user,
                "🔄 Your email subscription has been renewed by admin.\n\n"
                + "\n".join([f"▫️ `{email}`: `{old}` ➡️ `{new}`" for email, old, new in renewed[:30]])
                + (f"\n▫️ ... and {len(renewed) - 30} more" if len(renewed) > 30 else ""),
                parse_mode="Markdown"
            )
        except Exception as e:
            logger.error(f"Could not notify renewed user {target_user}: {e}")

        if admin_id and admin_id != ADMIN_ID:
            try:
                notify_main_admin(
                    f"🔄 Bulk Renewal by {get_user_display_name(admin_id)} ({admin_id})\n"
                    f"Target: {user_display} ({target_user})\n"
                    f"Renewed: {len(renewed)}"
                )
            except Exception as e:
                logger.error(f"Failed to notify main admin about bulk renewal: {e}")

    _send_user_email_management_panel(chat_id, target_user)


@bot.callback_query_handler(func=lambda call: call.data.startswith("bulk_renew_expired_"))
def handle_bulk_renew_expired(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    target_user = _callback_target(call.data.split("_"), 3)
    # Check authorization
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if not _target_allowed(call.from_user.id, target_user):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    expired_emails = get_user_expired_emails(target_user)
    if not expired_emails:
        bot.answer_callback_query(call.id, "No expired emails found.", show_alert=True)
        return

    renewed, skipped = renew_specific_emails_for_user(target_user, expired_emails, admin_user_id=call.from_user.id, action="renew_all_expired")
    
    bot.answer_callback_query(call.id, f"Renewed {len(renewed)} expired email(s)!")
    _send_bulk_renew_result(call.message.chat.id, target_user, renewed, skipped, title="✅ EXPIRED EMAILS RENEWED", admin_id=call.from_user.id)

@bot.callback_query_handler(func=lambda call: call.data.startswith("bulk_renew_tomorrow_"))
def handle_bulk_renew_tomorrow(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    target_user = _callback_target(call.data.split("_"), 3)
    # Check authorization
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if target_user not in get_manageable_users(call.from_user.id, include_self=True):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    tomorrow_emails = get_user_expiring_tomorrow_emails(target_user)
    if not tomorrow_emails:
        bot.answer_callback_query(call.id, "No emails expiring tomorrow.", show_alert=True)
        return

    renewed, skipped = renew_specific_emails_for_user(target_user, tomorrow_emails, admin_user_id=call.from_user.id, action="renew_all_tomorrow")
    
    bot.answer_callback_query(call.id, f"Renewed {len(renewed)} tomorrow email(s)!")
    _send_bulk_renew_result(call.message.chat.id, target_user, renewed, skipped, title="✅ TOMORROW EMAILS RENEWED", admin_id=call.from_user.id)

@bot.callback_query_handler(func=lambda call: call.data.startswith("keep_expired_"))
def handle_keep_expired(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    target_user = _callback_target(call.data.split("_"), 2)
    target_type, uid = _target_parts(target_user)

    expired_emails = web_dispatch.get_expired_emails(target_type, uid)
    if not expired_emails:
        bot.answer_callback_query(call.id, "No expired emails to remove.", show_alert=True)
        _send_user_email_management_panel(call.message.chat.id, target_user)
        return

    removed_count = 0
    for email in expired_emails:
        if web_dispatch.remove_email(target_type, uid, email):
            removed_count += 1

    bot.answer_callback_query(call.id, f"🗑️ Removed {removed_count} expired email(s)!")
    user_display = _target_display_name(target_user)
    bot.send_message(
        call.message.chat.id,
        f"🗑️ **EXPIRED EMAILS REMOVED**\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"User: `{user_display}` ({target_user})\n"
        f"Removed `{removed_count}` expired email(s) from this user.\n"
        f"━━━━━━━━━━━━━━━━━━━━",
        parse_mode="Markdown"
    )
    _send_user_email_management_panel(call.message.chat.id, target_user)


def get_renew_allow_new(target_user):
    return bool(storage.get_bot_setting(f"renew_allow_new:{target_user}", default=False))

def set_renew_allow_new(target_user, enabled):
    return storage.set_bot_setting(f"renew_allow_new:{target_user}", bool(enabled))

@bot.callback_query_handler(func=lambda call: call.data.startswith("toggle_renew_new_"))
def handle_toggle_renew_new(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    target_user = _callback_target(call.data.split("_"), 3)
    current = get_renew_allow_new(target_user)
    new_state = not current
    set_renew_allow_new(target_user, new_state)

    state = user_email_state.get(call.message.chat.id)
    if isinstance(state, dict) and state.get("target_user") == target_user:
        state["allow_new"] = new_state

    status_tag = "ON ✅" if new_state else "OFF ❌"
    bot.answer_callback_query(call.id, f"Allow New Emails: {'ON' if new_state else 'OFF'}")

    markup = types.InlineKeyboardMarkup(row_width=2)
    if state and (state.get("emails") or state.get("new_emails")):
        markup.add(
            types.InlineKeyboardButton("✅ Renew Collected", callback_data="confirm_renew_selected"),
            types.InlineKeyboardButton("❌ Cancel", callback_data="cancel_renew_selected")
        )
    markup.add(types.InlineKeyboardButton(f"✨ Allow New Emails: {status_tag}", callback_data=f"toggle_renew_new_{target_user}"))
    markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))

    try:
        bot.edit_message_reply_markup(chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=markup)
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("renew_selected_emails_"))
def handle_renew_selected_start(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "Access denied", show_alert=True)
        return

    target_user = _callback_target(call.data.split("_"), 3)
    # Check authorization
    if is_super_admin(call.from_user.id):
        if not _target_exists(target_user):
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        if target_user not in get_manageable_users(call.from_user.id, include_self=True):
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return

    allow_new = get_renew_allow_new(target_user)
    user_email_state[call.message.chat.id] = {
        "action": "renew_selected_collect",
        "target_user": target_user,
        "emails": [],
        "new_emails": [],
        "allow_new": allow_new
    }

    status_tag = "ON ✅" if allow_new else "OFF ❌"
    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton(f"✨ Allow New Emails: {status_tag}", callback_data=f"toggle_renew_new_{target_user}"),
        types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"),
        types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
    )

    bot.edit_message_text(
        "🔄 **RENEW SELECTED EMAILS**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"User: `{_target_display_name(target_user)}` ({target_user})\n\n"
        "Paste the emails you want to renew.\n"
        "• Existing assigned emails will be extended by 30 days.\n"
        "• When **Allow New Emails** is **ON**, unassigned emails you paste will be newly added with 30 days.\n"
        "• You can send multiple messages for 100+ emails.\n\n"
        "Toggle settings below, paste emails, then press **Renew Collected**.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state.get(m.chat.id, {}).get("action") == "renew_selected_collect")
def handle_renew_selected_collect_input(message):
    if not is_admin(message.from_user.id):
        return

    state = user_email_state.get(message.chat.id, {})
    target_user = state.get("target_user")
    allow_new = state.get("allow_new", False)
    
    parsed = parse_admin_emails(message.text or "")
    if not target_user or not parsed:
        bot.send_message(message.chat.id, "⚠️ Send valid email(s).")
        return

    assigned_set = set(get_user_assigned_emails_with_expired(target_user))
    valid = [email for email in parsed if email in assigned_set]
    not_assigned = [email for email in parsed if email not in assigned_set]

    collected = _unique_preserve_order((state.get("emails") or []) + valid)
    if allow_new:
        collected_new = _unique_preserve_order((state.get("new_emails") or []) + not_assigned)
        skipped_count = 0
    else:
        collected_new = state.get("new_emails") or []
        skipped_count = len(not_assigned)

    user_email_state[message.chat.id] = {
        "action": "renew_selected_collect",
        "target_user": target_user,
        "emails": collected,
        "new_emails": collected_new,
        "allow_new": allow_new
    }

    status_tag = "ON ✅" if allow_new else "OFF ❌"
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("✅ Renew Collected", callback_data="confirm_renew_selected"),
        types.InlineKeyboardButton("❌ Cancel", callback_data="cancel_renew_selected")
    )
    markup.add(types.InlineKeyboardButton(f"✨ Allow New Emails: {status_tag}", callback_data=f"toggle_renew_new_{target_user}"))
    markup.row(
        types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"),
        types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
    )

    new_msg = f"\n✨ New emails to assign (+30d): `{len(collected_new)}`" if allow_new else (f"\n⚠️ Unassigned/skipped this msg: `{skipped_count}` (turn ON 'Allow New Emails' to include)" if skipped_count else "")

    bot.send_message(
        message.chat.id,
        "✅ **RENEWAL LIST UPDATED**\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Selected existing emails: `{len(collected)}`"
        f"{new_msg}\n\n"
        "Send more emails, toggle settings, or press Renew Collected.",
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.callback_query_handler(func=lambda call: call.data == "confirm_renew_selected")
def handle_confirm_renew_selected(call):
    state = user_email_state.get(call.message.chat.id, {})
    if not is_admin(call.from_user.id) or state.get("action") != "renew_selected_collect":
        bot.answer_callback_query(call.id, "No selected renewal pending.", show_alert=True)
        return

    target_user = state.get("target_user")
    emails = state.get("emails") or []
    new_emails = state.get("new_emails") or []

    if not target_user or (not emails and not new_emails):
        bot.answer_callback_query(call.id, "No emails selected.", show_alert=True)
        return

    user_email_state.pop(call.message.chat.id, None)

    renewed, skipped = [], []
    if emails:
        renewed, skipped = renew_specific_emails_for_user(target_user, emails, admin_user_id=call.from_user.id, action="renew_selected")

    assigned_new_count = 0
    if new_emails:
        target_type, uid = _target_parts(target_user)
        new_expiry = (today_ist() + timedelta(days=DEFAULT_EXPIRY_DAYS)).strftime(DATE_FORMAT)
        added, already, inv = web_dispatch.assign_bulk(target_type, uid, [(e, new_expiry) for e in new_emails], allow_duplicates=True)
        assigned_new_count = len(added)
        for a_email, a_exp in added:
            renewed.append((a_email, "New Assignment", a_exp))

    summary_note = f"Renewed {len(renewed)} email(s)"
    if assigned_new_count:
        summary_note += f" (including {assigned_new_count} newly assigned)"
    bot.answer_callback_query(call.id, summary_note)
    _send_bulk_renew_result(call.message.chat.id, target_user, renewed, skipped, title="✅ SELECTED EMAILS RENEWED", admin_id=call.from_user.id)


@bot.callback_query_handler(func=lambda call: call.data == "cancel_renew_selected")
def handle_cancel_renew_selected(call):
    state = user_email_state.get(call.message.chat.id, {})
    target_user = state.get("target_user")

    user_email_state.pop(call.message.chat.id, None)
    bot.answer_callback_query(call.id, "Cancelled")
    
    markup = types.InlineKeyboardMarkup(row_width=2)
    if target_user:
        markup.add(types.InlineKeyboardButton("🔙 Back to User Emails", callback_data=f"manage_emails_{target_user}"))
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
    
    bot.send_message(call.message.chat.id, "❌ Selected renewal cancelled.", reply_markup=markup)

    if target_user:
        _send_user_email_management_panel(call.message.chat.id, target_user)

# =============================
# END OF FILE
# =============================