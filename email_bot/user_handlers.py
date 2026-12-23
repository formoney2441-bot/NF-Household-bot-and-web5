"""Admin callbacks, broadcast system, approval flow, permission editing, and user email/category processing.

Loaded by email_bot.main into one shared runtime context.
"""
from email_bot.permissions import API_ACCESS_PERMISSION

from email_bot.config import (bot, ADMIN_ID, logger, DATE_FORMAT, IST, DEFAULT_EXPIRY_DAYS,
    STATE_LOCK, user_email_state, user_category_state, progress_messages,
    broadcast_state, approval_state)
from email_bot.storage import (APPROVED_USERS, USER_EMAIL_ASSIGNMENTS, SUB_ADMIN_USERS, SUB_ADMIN_ASSIGNMENTS, ADMIN_CAN_EDIT_EXPIRY, WEB_USER_EMAIL_ASSIGNMENTS, save_approved_users, save_sub_admin_users, save_user_email_assignments, save_sub_admin_assignments, save_admin_expiry_permissions, generate_api_token, create_web_account_for_user, list_unified_accounts, format_web_user_id, get_web_user_permissions, get_web_user_identity, set_web_user_permissions, get_web_user_by_id, get_web_user_assigned_emails_with_expired, get_web_user_email_expiry, assign_web_user_emails_bulk, remove_web_user_email, set_web_user_email_expiry, replace_web_user_email, delete_telegram_user_and_assignments)
from email_bot.expiry import (sort_user_emails_by_expiry, get_user_email_expiry, is_user_email_expired, set_user_email_expiry, remove_email_from_user, assign_emails_to_user_bulk, assign_email_to_user, replace_user_email, get_emails_for_expiry_date, renew_emails_for_user_on_date, get_user_expiring_tomorrow_emails, get_user_expiring_tomorrow_count, get_user_assigned_emails_count, default_expiry_str, parse_expiry_date, normalize_expiry_date, add_exact_subscription_days, today_ist, parse_bulk_expiry_updates, parse_email_replacement_pairs, format_user_email_expiry_summary, _get_user_email_map, _user_key)
from email_bot.permissions import clean_user_label, get_user_list_label
from email_bot.permissions import is_admin, is_super_admin, is_sub_admin, get_user_display_name, get_user_permissions, get_manageable_users, update_user_commands, API_ACCESS_PERMISSION, find_duplicate_email_assignments, format_duplicate_warning, get_user_expired_emails, can_user_access_email, filter_user_emails, get_user_email_counts
from email_bot.messages import BotDesign, send_full_email_list, format_email_lines_grouped_by_date, chunk_lines, EXPIRY_FILTER_LABELS, get_user_assigned_emails, get_user_assigned_emails_with_expired
from email_bot.utils import (parse_emails, parse_admin_emails, safe_send_message,
    notify_main_admin, notify_admins, prompt_for_email_assignment,
    send_admin_channel_update_or_owner_fallback, log_user_access, demote_sub_admin)
from email_bot.broadcast import broadcast_to_users
from email_bot.email_fetcher import fetch_emails_concurrently, fetch_email_for_account  # <-- Added
from telebot import types
import time, re, threading, os, sys

# ... rest of file unchanged (all other functions remain as before)



@bot.callback_query_handler(func=lambda call: call.data.startswith("admin_"))
def handle_admin_panel_callbacks(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return
    
    action = call.data.split('_')[1]

    if action == "users":
        handle_user_management(call)
    elif action == "web":
        handle_web_user_management(call)
    elif action == "admins":
        # Only super admin can access admin management
        if not is_super_admin(call.from_user.id):
            bot.answer_callback_query(call.id, "🔒 Access Denied: Super Admin only.", show_alert=True)
            return
        handle_admin_management(call)
    elif action == "broadcast":
        # Only super admin can access broadcast
        if not is_super_admin(call.from_user.id):
            bot.answer_callback_query(call.id, "🔒 Access Denied: Super Admin only.", show_alert=True)
            return
        handle_broadcast_system(call)


def handle_user_management(call):
    """Show visible Telegram accounts; Web accounts are managed from Web manage."""
    is_super = is_super_admin(call.from_user.id)
    manageable_user_ids = set(get_manageable_users(call.from_user.id, include_self=True))
    buttons = []

    # Pending accounts are intentionally included for the Super Admin. Web-only
    # accounts are excluded here and are managed exclusively from Web manage.
    for account in list_unified_accounts(include_pending=is_super):
        tg_id = account.get("telegram_id")

        if tg_id is None:
            continue

        # Sub-admins may only see their assigned Telegram identities. Web-only
        # accounts have no Telegram identity and are Super Admin-only.
        if not is_super and (tg_id is None or tg_id not in manageable_user_ids):
            continue
        if not is_super and tg_id is not None and is_admin(tg_id) and tg_id != call.from_user.id:
            continue

        approved = account.get("approved", False)

        # Show only the username (or a letters-only name) — no status text or TG ID.
        tg_identity = next((i for i in account.get("identities", []) if i.get("type") == "telegram"), {})
        stored_name = APPROVED_USERS.get(tg_id, {}).get("name") if isinstance(APPROVED_USERS.get(tg_id), dict) else None
        display_name = clean_user_label(
            username=tg_identity.get("username"),
            full_name=stored_name or tg_identity.get("full_name") or account.get("full_name"),
        )
        if tg_id == ADMIN_ID:
            display_name = f"👑 {display_name}"
        elif is_sub_admin(tg_id):
            display_name = f"🔑 {display_name}"
        callback_data = f"edit_{tg_id}" if approved else "no_op"

        # Pending users keep a small marker because their button is inactive.
        label = display_name if approved else f"⏳ {display_name}"
        buttons.append(types.InlineKeyboardButton(label[:64], callback_data=callback_data))

    if not buttons:
        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=("💎 **USER MANAGEMENT** 💎\n"
                      "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                      "👤 No visible users found.\n"
                      "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
            )
        except Exception:
            pass
        return

    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🔍 Search Email/User", callback_data="search_email_user_from_users"))
    for button in buttons:
        markup.add(button)
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))

    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=("💎 **USER MANAGEMENT** 💎\n"
                  "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                  "👤 All visible Telegram users:\n"
                  "⏳ = Pending\n"
                  "Web users are managed from 🌐 Web manage.\n"
                  "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"),
            reply_markup=markup
        )
        bot.answer_callback_query(call.id)
    except Exception as exc:
        logger.error(f"Error showing unified user management: {exc}")


def handle_web_user_management(call):
    """Show Web accounts separately from Telegram account management."""
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admin only.", show_alert=True)
        return

    buttons = []
    for account in list_unified_accounts(include_pending=True):
        web_id = account.get("web_id")
        if web_id is None:
            continue
        approved = account.get("approved", False)
        display = clean_user_label(account.get("username"), account.get("full_name"), fallback="Web User")
        email_count = len(get_web_user_assigned_emails_with_expired(web_id))
        label = f"{display} · {email_count} email(s)" if approved else f"⏳ {display} · {email_count} email(s)"
        buttons.append(types.InlineKeyboardButton(label[:64], callback_data=f"web_info_{web_id}"))

    markup = types.InlineKeyboardMarkup()
    for button in buttons:
        markup.add(button)
    if not buttons:
        text = "🌐 **WEB USERS** 🌐\n━━━━━━━━━━━━━━━━━━━━\nNo Web users found."
    else:
        text = ("🌐 **WEB USERS** 🌐\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "⏳ = Pending\n"
                "Select a Web user to manage access, permissions, and expiry.")
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
    bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id,
                          text=text, reply_markup=markup, parse_mode="Markdown")
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data in ("admin_web_users", "admin_web"))
def callback_admin_web_users(call):
    handle_web_user_management(call)



def _web_email_panel(call, web_id):
    """Render email assignments for a Web user."""
    emails = get_web_user_assigned_emails_with_expired(web_id)
    lines = ["📧 **WEB USER EMAIL ACCESS**", "━━━━━━━━━━━━━━━━━━━━"]
    if emails:
        for email in emails[:40]:
            lines.append(f"• `{email}` — `{get_web_user_email_expiry(web_id, email) or 'No expiry'}`")
        if len(emails) > 40:
            lines.append(f"• ... and {len(emails) - 40} more")
    else:
        lines.append("No emails assigned.")
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(types.InlineKeyboardButton("➕ Add Emails", callback_data=f"web_email_add_{web_id}"),
               types.InlineKeyboardButton("➖ Remove Emails", callback_data=f"web_email_remove_{web_id}"))
    markup.add(types.InlineKeyboardButton("🔄 Replace Email", callback_data=f"web_email_replace_{web_id}"))
    markup.add(types.InlineKeyboardButton("📅 Edit Expiry", callback_data=f"web_email_expiry_{web_id}"))
    markup.add(types.InlineKeyboardButton("🔙 Back to Web User", callback_data=f"web_info_{web_id}"))
    bot.edit_message_text(chat_id=call.message.chat.id, message_id=call.message.message_id,
                          text="\n".join(lines), reply_markup=markup, parse_mode="Markdown")


@bot.callback_query_handler(func=lambda call: call.data.startswith("web_emails_"))
def handle_web_user_emails(call):
    if not _web_callback_admin(call):
        return
    try:
        web_id = int(call.data.split("_")[2])
        if not get_web_user_by_id(web_id):
            raise ValueError
        call.data = f"manage_emails_web_{web_id}"
        from email_bot.admin_handlers import handle_manage_user_emails
        handle_manage_user_emails(call)
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Web user not found.", show_alert=True)


@bot.callback_query_handler(func=lambda call: call.data.startswith("web_email_add_") or call.data.startswith("web_email_remove_") or call.data.startswith("web_email_expiry_") or call.data.startswith("web_email_replace_"))
def start_web_email_action(call):
    if not _web_callback_admin(call):
        return
    try:
        action, web_id = call.data.rsplit("_", 1)
        web_id = int(web_id)
        if not get_web_user_by_id(web_id):
            raise ValueError
        action_name = {"web_email_add": "add", "web_email_remove": "remove", "web_email_expiry": "expiry", "web_email_replace": "replace"}[action]
        user_email_state[call.message.chat.id] = {"action": f"web_{action_name}", "web_id": web_id}
        prompts = {
            "add": "➕ Send email addresses, one per line. They will use the default expiry date.",
            "remove": "➖ Send the assigned email addresses to remove, one per line.",
            "expiry": "📅 Send one update per line in the form:\nemail@example.com YYYY-MM-DD",
            "replace": "🔄 Send one replacement per line:\nold@example.com -> new@example.com",
        }
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            types.InlineKeyboardButton("❌ Cancel", callback_data=f"manage_emails_web_{web_id}"),
            types.InlineKeyboardButton("🔙 Back to Web User", callback_data=f"web_info_{web_id}")
        )
        markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
        bot.edit_message_text(prompts[action_name], call.message.chat.id, call.message.message_id,
                              reply_markup=markup)
        bot.answer_callback_query(call.id)
    except (KeyError, ValueError):
        bot.answer_callback_query(call.id, "Invalid Web user.", show_alert=True)


@bot.message_handler(func=lambda m: isinstance(user_email_state.get(m.chat.id), dict) and user_email_state[m.chat.id].get("action") in ("web_add", "web_remove", "web_expiry", "web_replace"))
def handle_web_email_action_input(message):
    if not is_super_admin(message.from_user.id):
        return
    state = user_email_state.pop(message.chat.id, {})
    web_id = state.get("web_id")
    action = state.get("action")
    if not web_id:
        bot.send_message(message.chat.id, "⚠️ Web-user session expired. Please start again.")
        return
    if action == "web_add":
        emails = parse_admin_emails(message.text or "")
        if not emails:
            bot.send_message(message.chat.id, "⚠️ No valid email addresses found.")
            return
        expiry = default_expiry_str()
        added, already, invalid = assign_web_user_emails_bulk(web_id, [(email, expiry) for email in emails])
        result = f"✅ Added {len(added)}; already assigned {len(already)}; invalid {len(invalid)}."
    elif action == "web_remove":
        emails = parse_admin_emails(message.text or "")
        if not emails:
            bot.send_message(message.chat.id, "⚠️ No valid email addresses found.")
            return
        removed = sum(remove_web_user_email(web_id, email) for email in emails)
        result = f"✅ Removed {removed} email(s)."
    elif action == "web_expiry":
        updates, invalid_lines = parse_bulk_expiry_updates(message.text or "")
        changed = sum(set_web_user_email_expiry(web_id, email, date) for email, date in updates)
        result = f"✅ Updated {changed} expiry date(s); not assigned {len(updates) - changed}; invalid {len(invalid_lines)}."
    else:
        replacements, invalid_lines = parse_email_replacement_pairs(message.text or "")
        changed = 0
        conflicts = []
        for old_email, new_email in replacements:
            ok, reason = replace_web_user_email(web_id, old_email, new_email)
            if ok:
                changed += 1
            else:
                conflicts.append(reason)
        result = f"✅ Replaced {changed} email(s); failed {len(replacements) - changed}; invalid {len(invalid_lines)}."
    
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.row(
        types.InlineKeyboardButton("📧 Manage Emails", callback_data=f"manage_emails_web_{web_id}"),
        types.InlineKeyboardButton("👤 Web User Details", callback_data=f"web_info_{web_id}")
    )
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
    bot.send_message(message.chat.id, result, reply_markup=markup)


@bot.callback_query_handler(func=lambda call: call.data.startswith("web_info_"))
def show_web_user_info(call):
    """Show details for a Web-only or linked Web account."""
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Web-only accounts are visible to the Super Admin only.", show_alert=True)
        return

    try:
        web_id = int(call.data.split("_")[2])
        identity = get_web_user_identity(web_id)
        if not identity:
            bot.answer_callback_query(call.id, "Web user not found.", show_alert=True)
            return
        permissions = get_web_user_permissions(web_id)
        status = "⏳ Pending"
        linked_tg = identity.get("telegram_id") or "Not linked"
        for account in list_unified_accounts(include_pending=True):
            if account.get("web_id") == web_id:
                status = "✅ Approved" if account.get("approved") else "⏳ Pending"
                break
        username = identity.get("username") or "(no username)"
        full_name = identity.get("full_name") or "(no name)"
        markup = types.InlineKeyboardMarkup()
        permission_keys = ["Household", "Reset", "Login Code", "Verify Email", "TV Login", "Verification Code", "Verification Code After Login", API_ACCESS_PERMISSION]
        perm_buttons = []
        for permission in permission_keys:
            marker = "✅" if permission in permissions else "➕"
            action = "web_revoke" if permission in permissions else "web_grant"
            perm_buttons.append(types.InlineKeyboardButton(
                f"{marker} {permission}", callback_data=f"{action}_{web_id}_{permission}"
            ))
        for i in range(0, len(perm_buttons), 2):
            markup.row(*perm_buttons[i:i+2])

        if status == "⏳ Pending":
            markup.add(types.InlineKeyboardButton("✅ Approve Web User", callback_data=f"web_approve_{web_id}"))
        else:
            markup.add(types.InlineKeyboardButton("⏳ Set Pending", callback_data=f"web_reject_{web_id}"))
        markup.add(types.InlineKeyboardButton(f"📧 Manage Emails ({len(get_web_user_assigned_emails_with_expired(web_id))})", callback_data=f"manage_emails_web_{web_id}"))
        markup.add(types.InlineKeyboardButton("❌ Remove Web User", callback_data=f"web_remove_user_{web_id}"))
        markup.row(
            types.InlineKeyboardButton("🔙 Back to Web Users", callback_data="admin_web_users"),
            types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
        )
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=("🌐 **WEB USER DETAILS** 🌐\n"
                  "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                  f"👤 Username: @{str(username).lstrip('@')}\n"
                  f"🪪 Web ID: {format_web_user_id(web_id)}\n"
                  f"📛 Name: {full_name}\n"
                  f"🔗 Telegram ID: {linked_tg}\n"
                  f"📌 Status: {status}\n\n"
                  f"🔒 Permissions: {', '.join(permissions or ['None'])}\n"
                  "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"),
            reply_markup=markup
        )
        bot.answer_callback_query(call.id)
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid Web user.", show_alert=True)
    except Exception as exc:
        logger.error(f"Error showing Web user details: {exc}")
        bot.answer_callback_query(call.id, "Could not load Web user.", show_alert=True)


@bot.callback_query_handler(func=lambda call: call.data.startswith("web_remove_user_"))
def handle_web_user_remove(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admin only.", show_alert=True)
        return
    try:
        parts = call.data.split("_")
        web_id = int(parts[3])
        user = get_web_user_by_id(web_id)
        if not user:
            bot.answer_callback_query(call.id, "Web user not found.", show_alert=True)
            return

        from email_bot import web_dispatch
        if not web_dispatch.remove_user("web", web_id):
            bot.answer_callback_query(call.id, "Could not remove Web user.", show_alert=True)
            return

        bot.answer_callback_query(call.id, "❌ Web user removed")
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            types.InlineKeyboardButton("🔙 Back to Web Users", callback_data="admin_web_users"),
            types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
        )
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=(
                "🌐 **WEB USER REMOVED** 🌐\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"✅ Web user `web_{web_id}` (@{user.get('username') or web_id}) and all email assignments have been removed successfully.\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
            reply_markup=markup
        )
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid Web user.", show_alert=True)
    except Exception as exc:
        logger.error(f"Error removing Web user: {exc}")
        bot.answer_callback_query(call.id, "Error removing Web user.", show_alert=True)


def _web_callback_admin(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admin only.", show_alert=True)
        return False
    return True


@bot.callback_query_handler(func=lambda call: call.data.startswith("web_approve_") or call.data.startswith("web_reject_"))
def update_web_user_status_from_telegram(call):
    if not _web_callback_admin(call):
        return
    try:
        parts = call.data.split("_")
        web_id = int(parts[2])
        approved = parts[1] == "approve"
        user = get_web_user_by_id(web_id)
        if not user:
            bot.answer_callback_query(call.id, "Web user not found.", show_alert=True)
            return
        from email_bot.storage import sync_account_approval
        if not sync_account_approval('web', web_id, approved, 'telegram', call.from_user.id):
            bot.answer_callback_query(call.id, "Web user not found.", show_alert=True)
            return
        bot.answer_callback_query(call.id, "✅ Web user approved" if approved else "⏳ Web user set to pending")
        show_web_user_info(call)
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid Web user.", show_alert=True)


@bot.callback_query_handler(func=lambda call: call.data.startswith("web_grant_") or call.data.startswith("web_revoke_"))
def update_web_user_permission_from_telegram(call):
    if not _web_callback_admin(call):
        return
    try:
        _, action, payload = call.data.split("_", 2)
        web_id_text, permission = payload.split("_", 1)
        web_id = int(web_id_text)
        allowed = {"Household", "Reset", "Login Code", "Verify Email", "TV Login", "Verification Code", "Verification Code After Login", API_ACCESS_PERMISSION}
        if permission not in allowed:
            bot.answer_callback_query(call.id, "Invalid permission.", show_alert=True)
            return
        current = get_web_user_permissions(web_id)
        if action == "grant" and permission not in current:
            current.append(permission)
        elif action == "revoke" and permission in current:
            current.remove(permission)
        if not set_web_user_permissions(web_id, current):
            bot.answer_callback_query(call.id, "Could not update permissions.", show_alert=True)
            return
        bot.answer_callback_query(call.id, "✅ Permission granted" if action == "grant" else "❌ Permission revoked")
        show_web_user_info(call)
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid Web user or permission.", show_alert=True)


def handle_admin_management(call):
    # Only accessible by Super Admin (checked in caller)
    super_admin_name = get_user_display_name(ADMIN_ID)
    
    sub_admins = []
    for admin_id in SUB_ADMIN_USERS:
        name = get_user_display_name(admin_id)
        sub_admins.append(f"   • {name}")
    
    admin_text = (
        "💎 **ADMIN MANAGEMENT** 💎\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👑 **Super Admin:** {super_admin_name}\n\n"
        f"🔑 **Sub Admins:**\n{chr(10).join(sub_admins) if sub_admins else '   • None'}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"◆◇◆ Total Admins: **{1 + len(SUB_ADMIN_USERS)}** ◆◇◆"
    )
    
    markup = types.InlineKeyboardMarkup()
    
    if is_super_admin(call.from_user.id):
        markup.add(
            types.InlineKeyboardButton("➕ Promote User", callback_data="promote_user"),
            types.InlineKeyboardButton("➖ Remove Sub Admin", callback_data="remove_admin_list")
        )
        if SUB_ADMIN_USERS:
            markup.add(types.InlineKeyboardButton("⚙️ Expiry Permissions", callback_data="manage_expiry_perms"))
    
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=admin_text,
            reply_markup=markup
        )
    except Exception:
        pass


def _show_expiry_permissions_panel(chat_id, message_id):
    """Show expiry permission toggles for all sub-admins."""
    markup = types.InlineKeyboardMarkup(row_width=1)

    for admin_id in SUB_ADMIN_USERS:
        name = get_user_display_name(admin_id)
        can_edit = ADMIN_CAN_EDIT_EXPIRY.get(admin_id, ADMIN_CAN_EDIT_EXPIRY.get(str(admin_id), False))
        status = "✅ Can Edit" if can_edit else "❌ Cannot Edit"
        icon = "🟢" if can_edit else "🔴"
        markup.add(types.InlineKeyboardButton(
            f"{icon} {name} — {status}",
            callback_data=f"toggle_expiry_perm_{admin_id}"
        ))

    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Management", callback_data="admin_admins"))

    bot.edit_message_text(
        chat_id=chat_id,
        message_id=message_id,
        text=(
            "⚙️ **EXPIRY EDIT PERMISSIONS**\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Choose which sub-admins can **edit expiry dates**.\n"
            "Sub-admins without this permission can only\n"
            "assign emails and renew — but **cannot** change expiry dates.\n\n"
            "🟢 = Can edit expiry\n"
            "🔴 = Cannot edit expiry\n"
            "━━━━━━━━━━━━━━━━━━━━"
        ),
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.callback_query_handler(func=lambda call: call.data == "manage_expiry_perms")
def handle_expiry_permissions_panel(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admin only.", show_alert=True)
        return
    _show_expiry_permissions_panel(call.message.chat.id, call.message.message_id)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("toggle_expiry_perm_"))
def handle_toggle_expiry_permission(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admin only.", show_alert=True)
        return

    try:
        target_admin_id = int(call.data.split("_")[3])
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid request.", show_alert=True)
        return

    if target_admin_id not in SUB_ADMIN_USERS:
        bot.answer_callback_query(call.id, "This user is not a sub-admin.", show_alert=True)
        return

    current = ADMIN_CAN_EDIT_EXPIRY.get(target_admin_id, ADMIN_CAN_EDIT_EXPIRY.get(str(target_admin_id), False))
    ADMIN_CAN_EDIT_EXPIRY[target_admin_id] = not current
    ADMIN_CAN_EDIT_EXPIRY[str(target_admin_id)] = not current
    save_admin_expiry_permissions()

    name = get_user_display_name(target_admin_id)
    new_status = "✅ Can Edit Expiry" if not current else "❌ Cannot Edit Expiry"
    bot.answer_callback_query(call.id, f"{name}: {new_status}")

    _show_expiry_permissions_panel(call.message.chat.id, call.message.message_id)


def handle_broadcast_system(call):
    # Only accessible by Super Admin (checked in caller)
    user_count = len(APPROVED_USERS) - 1
    
    broadcast_text = (
        "💎 **BROADCAST SYSTEM** 💎\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 **Recipients:** {user_count} approved users\n"
        "📢 **Status:** Ready to send\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "◆◇◆ Click to create broadcast ◆◇◆"
    )
    
    markup = types.InlineKeyboardMarkup()
    if user_count > 0:
        markup.add(types.InlineKeyboardButton("📝 Create Broadcast", callback_data="create_broadcast"))
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=broadcast_text,
            reply_markup=markup
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "back_to_admin")
def back_to_admin_panel(call):
    if not is_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return
    
    from email_bot.admin_handlers import _build_admin_panel_markup
    markup = _build_admin_panel_markup(call.from_user.id)

    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=BotDesign.admin_panel_main(call.from_user.id),
            reply_markup=markup,
            parse_mode="Markdown"
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "create_broadcast")
def start_broadcast_creation(call):
    if not is_super_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied: Super Admin only.")
        except Exception:
            pass
        return
    
    user_count = len(APPROVED_USERS) - 1
    if user_count == 0:
        try:
            bot.answer_callback_query(call.id, "📭 No users to broadcast to")
        except Exception:
            pass
        return
    
    broadcast_state[call.message.chat.id] = {"status": "waiting_message", "type": None, "content": None}
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"💎 **CREATE BROADCAST** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n📢 Send me the message or image to broadcast to **{user_count}** users:\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
    except Exception:
        pass


@bot.message_handler(func=lambda m: broadcast_state.get(m.chat.id, {}).get("status") == "waiting_message",  
                       content_types=['text', 'photo'])
def handle_broadcast_message_input(message):
    if not is_super_admin(message.from_user.id):
        return
    
    user_count = len(APPROVED_USERS) - 1
    
    if message.content_type == 'text':
        broadcast_text = message.text
        broadcast_state[message.chat.id] = {
            "status": "ready_to_send",  
            "type": "text",  
            "content": broadcast_text
        }
        
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton("✅ Send Broadcast", callback_data="confirm_broadcast"),
            types.InlineKeyboardButton("❌ Cancel", callback_data="cancel_broadcast")
        )
        
        bot.send_message(
            message.chat.id,
            BotDesign.broadcast_preview(broadcast_text, user_count),
            reply_markup=markup
        )
    
    elif message.content_type == 'photo':
        photo_file_id = message.photo[-1].file_id
        caption = message.caption or ""
        
        broadcast_state[message.chat.id] = {
            "status": "ready_to_send",  
            "type": "photo",  
            "content": {
                "file_id": photo_file_id,
                "caption": caption
            }
        }
        
        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton("✅ Send Broadcast", callback_data="confirm_broadcast"),
            types.InlineKeyboardButton("❌ Cancel", callback_data="cancel_broadcast")
        )
        
        preview_text = BotDesign.broadcast_preview(
            f"[IMAGE BROADCAST]\nCaption: {caption if caption else 'No caption'}",  
            user_count
        )
        bot.send_photo(
            message.chat.id,
            photo_file_id,
            caption=preview_text,
            reply_markup=markup
        )


@bot.callback_query_handler(func=lambda call: call.data in ["confirm_broadcast", "cancel_broadcast"])
def handle_broadcast_confirmation(call):
    if not is_super_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied: Super Admin only.")
        except Exception:
            pass
        return
    
    if call.data == "cancel_broadcast":
        if call.message.chat.id in broadcast_state:
            del broadcast_state[call.message.chat.id]
        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text="💎 **BROADCAST CANCELLED** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n❌ Broadcast has been cancelled\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
            bot.answer_callback_query(call.id, "Broadcast cancelled")
        except Exception:
            pass
        return
    
    broadcast_data = broadcast_state.get(call.message.chat.id)
    if not broadcast_data or broadcast_data.get("status") != "ready_to_send":
        try:
            bot.answer_callback_query(call.id, "❌ No broadcast content found")
        except Exception:
            pass
        return
    
    try:
        if broadcast_data["type"] == "text":
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text="💎 **SENDING BROADCAST** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n📤 Sending messages... Please wait\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
        else:
            bot.send_message(
                call.message.chat.id,
                "💎 **SENDING BROADCAST** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n📤 Sending images... Please wait\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
    except Exception:
        pass
    
    total, successful, failed = broadcast_to_users(broadcast_data)
    
    if call.message.chat.id in broadcast_state:
        del broadcast_state[call.message.chat.id]
    
    result_message = BotDesign.broadcast_complete(
        f"[{broadcast_data['type'].upper()} BROADCAST]",  
        total, successful, failed
    )
    
    try:
        if broadcast_data["type"] == "text":
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=result_message
            )
        else:
            bot.send_message(call.message.chat.id, result_message)
        bot.answer_callback_query(call.id, f"✅ Sent to {successful}/{total} users")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data == "promote_user")
def show_promotion_list(call):
    if not is_super_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Only super admin can promote users")
        except Exception:
            pass
        return
        
    eligible_users = []
    for uid in APPROVED_USERS:
        if uid != ADMIN_ID and uid not in SUB_ADMIN_USERS:
            eligible_users.append(uid)
            
    if not eligible_users:
        try:
            bot.answer_callback_query(call.id, "No eligible users to promote.", show_alert=True)
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text="💎 **PROMOTE USER** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 No eligible users to promote.\nA user must be approved first.\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
        except Exception:
            pass
        return

    buttons = []
    for uid in eligible_users:
        try:
            display_name = get_user_display_name(uid)
            buttons.append(types.InlineKeyboardButton(
                f"👑 {display_name}",  
                callback_data=f"promote_confirm_{uid}"
            ))
        except Exception as e:
            logger.error(f"Could not get info for promotion candidate {uid}: {e}")

    markup = types.InlineKeyboardMarkup()
    for btn in buttons:
        markup.add(btn)
        
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Management", callback_data="admin_admins"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text="💎 **PROMOTE USER TO SUB ADMIN** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 Select a user to promote:\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            reply_markup=markup
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("promote_confirm_"))
def handle_admin_promotion_confirm(call):
    if not is_super_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return

    try:
        user_id = int(call.data.split("_")[2])
        
        if user_id == ADMIN_ID or user_id in SUB_ADMIN_USERS:
            bot.answer_callback_query(call.id, "User is already an admin.", show_alert=True)
            return

        display_name = get_user_display_name(user_id)
        
        SUB_ADMIN_USERS.add(user_id)
        APPROVED_USERS[user_id]['permissions'] = ["Household", "Reset", "Login Code", "Verify Email", "TV Login"]
        save_approved_users()
        save_sub_admin_users()
        
        update_user_commands(user_id)
        
        try:
            bot.send_message(
                user_id,
                BotDesign.admin_promotion_message(display_name, user_id)
            )
        except Exception as e:
            logger.error(f"Could not notify new sub admin {user_id}: {str(e)}")
        
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=f"💎 **PROMOTION SUCCESSFUL** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n✅ {display_name} (ID: {user_id}) has been promoted to Sub Admin.\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
        bot.answer_callback_query(call.id, "Promotion successful!")

    except Exception as e:
        logger.error(f"Error during promotion confirmation: {e}")
        bot.answer_callback_query(call.id, "An error occurred.", show_alert=True)


@bot.callback_query_handler(func=lambda call: call.data == "remove_admin_list")
def show_admin_removal_list(call):
    if not is_super_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Only super admin can remove sub admins")
        except Exception:
            pass
        return
    
    if not SUB_ADMIN_USERS:
        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text="💎 **SUB ADMIN REMOVAL** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 No sub admins to remove\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            )
        except Exception:
            pass
        return
    
    buttons = []
    for admin_id in SUB_ADMIN_USERS:
        name = get_user_display_name(admin_id)
        buttons.append(types.InlineKeyboardButton(
            f"❌ {name}",  
            callback_data=f"remove_admin_{admin_id}"
        ))
    
    markup = types.InlineKeyboardMarkup()
    for btn in buttons:
        markup.add(btn)
    
    markup.add(types.InlineKeyboardButton("🔙 Back to Admin Management", callback_data="admin_admins"))
    
    try:
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text="💎 **REMOVE SUB ADMIN** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n👤 Select sub admin to remove:\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            reply_markup=markup
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("remove_admin_confirm_"))
def handle_admin_removal_confirm(call):
    """Finalize sub admin removal after the owner chooses what to do with assigned users."""
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    try:
        parts = call.data.split("_")
        admin_id = int(parts[3])
        mode = parts[4]
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid removal request", show_alert=True)
        return

    if admin_id not in SUB_ADMIN_USERS:
        bot.answer_callback_query(call.id, "This user is no longer a sub admin.", show_alert=True)
        return

    display_name = get_user_display_name(admin_id)
    remove_assigned_users = mode == "remove"

    assigned_users, removed_user_count = demote_sub_admin(admin_id, remove_assigned_users=remove_assigned_users)

    kept_or_removed = (
        f"🗑️ Assigned users removed: **{removed_user_count}**"
        if remove_assigned_users
        else f"👤 Assigned users kept as normal users: **{len(assigned_users)}**"
    )

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=(
            "💎 **SUB ADMIN REMOVED** 💎\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"✅ Sub Admin `{display_name}` has been removed.\n"
            f"{kept_or_removed}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id, "✅ Sub admin removed")


@bot.callback_query_handler(func=lambda call: call.data == "remove_admin_cancel")
def handle_admin_removal_cancel(call):
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Access denied", show_alert=True)
        return

    bot.edit_message_text(
        "❌ Sub admin removal cancelled.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id
    )
    bot.answer_callback_query(call.id, "Cancelled")


@bot.callback_query_handler(func=lambda call: call.data.startswith("remove_admin_") and not call.data.startswith(("remove_admin_confirm_", "remove_admin_cancel")))
def handle_admin_removal(call):
    """Ask owner whether assigned normal users should also be removed."""
    if not is_super_admin(call.from_user.id):
        try:
            bot.answer_callback_query(call.id, "🔒 Access denied")
        except Exception:
            pass
        return

    try:
        admin_id = int(call.data.split("_")[2])
    except (IndexError, ValueError):
        bot.answer_callback_query(call.id, "Invalid sub admin", show_alert=True)
        return

    if admin_id not in SUB_ADMIN_USERS:
        bot.answer_callback_query(call.id, "This user is not a sub admin.", show_alert=True)
        return

    display_name = get_user_display_name(admin_id)
    assigned_users = SUB_ADMIN_ASSIGNMENTS.get(admin_id, [])

    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(types.InlineKeyboardButton("✅ Remove Sub Admin Only", callback_data=f"remove_admin_confirm_{admin_id}_keep"))
    markup.add(types.InlineKeyboardButton("🗑️ Remove Sub Admin + Assigned Users", callback_data=f"remove_admin_confirm_{admin_id}_remove"))
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data="remove_admin_cancel"))

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=(
            "⚠️ **CONFIRM SUB ADMIN REMOVAL** ⚠️\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 Sub Admin: `{display_name}`\n"
            f"🏷 ID: `{admin_id}`\n"
            f"👤 Assigned Users: **{len(assigned_users)}**\n\n"
            "Choose what should happen to users assigned under this sub admin."
        ),
        reply_markup=markup,
        parse_mode="Markdown"
    )
    bot.answer_callback_query(call.id)


def ensure_super_admin_permissions():
    """Ensure super admin always has all permissions"""
    if ADMIN_ID in APPROVED_USERS:
        required_permissions = ["Household", "Reset", "Login Code", "Verification Code", "Verification Code After Login", "Verify Email", "TV Login", API_ACCESS_PERMISSION]
        current_permissions = get_user_permissions(ADMIN_ID)
        
        # Add any missing permissions
        for perm in required_permissions:
            if perm not in current_permissions:
                if ADMIN_ID not in APPROVED_USERS:
                    APPROVED_USERS[ADMIN_ID] = {"permissions": [], "approved_by": ADMIN_ID, "name": "Super Admin"}
                APPROVED_USERS[ADMIN_ID]['permissions'].append(perm)
                logger.info(f"Added missing permission '{perm}' to super admin")
        
        save_approved_users()
        logger.info(f"Final super admin permissions: {get_user_permissions(ADMIN_ID)}")

# Call this in main after loading approved users

@bot.message_handler(commands=['web'])
def handle_web_credentials(message):
    """Regenerate and send web credentials for an approved Telegram user."""
    user_id = message.from_user.id
    if user_id not in APPROVED_USERS:
        bot.reply_to(message, "You must be approved before requesting web access.")
        return
    regenerate = len(message.text.split()) > 1 and message.text.split()[1].lower() == 'reset'
    result = create_web_account_for_user(user_id, get_user_display_name(user_id), regenerate=regenerate)
    if not result.get('success'):
        bot.reply_to(message, "Could not generate web credentials. Please contact an admin.")
        return
    if not result.get('password'):
        bot.reply_to(message, f"Your existing web username is `{result['username']}`. Use your current password. Send `/web reset` only if you need new credentials.", parse_mode="Markdown")
        return
    bot.send_message(
        message.chat.id,
        BotDesign.approved_message(
            web_username=result['username'],
            web_password=result['password'],
            web_url=os.environ.get('PUBLIC_API_URL', 'http://localhost:5000'),
        ),
    )


@bot.message_handler(func=lambda m: bool(m.text) and m.chat.id not in user_email_state and  
                                     any('@' in word for word in m.text.split()))
def handle_email_input(message):
    user_id = message.from_user.id
    
    if not message.text:
        return
    email_input = message.text.strip()
    email_list = parse_emails(email_input)
    
    if not email_list:
        bot.send_message(
            message.chat.id,
            "❌ No valid emails found. Please enter valid email addresses separated by commas or new lines."
        )
        return
    
    if not is_super_admin(user_id):
        unauthorized_emails = [email for email in email_list if not can_user_access_email(user_id, email)]
        if unauthorized_emails:
            bot.send_message(
                message.chat.id,
                f"🔒 Access denied for the following emails:\n"
                f"{chr(10).join([f'• {email}' for email in unauthorized_emails])}\n\n"
                f"Please use only your assigned emails."
            )
            return
    
    user_email_state[message.chat.id] = email_list
    
    markup = types.InlineKeyboardMarkup(row_width=1)
    
    user_permissions = get_user_permissions(user_id)
    
    # Verify Email is available to everyone
    if "Verify Email" in user_permissions:
        markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['Verify Email']} Verify Email", callback_data="category_Verify Email"))

    if "Household" in user_permissions:
        markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['Household']} Household Code", callback_data="category_Household"))
    if "Reset" in user_permissions:
        markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['Reset']} Reset Password", callback_data="category_Reset"))
    if "Login Code" in user_permissions:
        markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['Login Code']} Sign-in Code", callback_data="category_Login Code"))
    if "TV Login" in user_permissions:
        markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['TV Login']} TV Login Link", callback_data="category_TV Login"))
    
    # Allows authorized users to see and select the Verification Code if Super Admin gave it to them
    if "Verification Code" in user_permissions:
       markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['Verification Code']} Verification Code", callback_data="category_Verification Code"))
    if "Verification Code After Login" in user_permissions:
       markup.add(types.InlineKeyboardButton(f"{BotDesign.EMOJI_MAP['Verification Code After Login']} Verification Code After Login", callback_data="category_Verification Code After Login"))
    
    bot.send_message(
        message.chat.id,
        f"📧 Detected {len(email_list)} email(s)\n\n"
        f"{BotDesign.category_choice(', '.join(email_list[:3]) + ('...' if len(email_list) > 3 else ''))}",
        reply_markup=markup
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("category_"))
def handle_category_choice(call):
    user_id = call.from_user.id
    chat_id = call.message.chat.id
    
    email_list = user_email_state.get(chat_id)
    if not email_list:
        try:
            bot.answer_callback_query(call.id, "❌ Session expired. Please start over with /start")
        except Exception:
            pass
        return
    
    category = call.data.split("_", 1)[1]
    
    # Check if user has permission for this category
    user_permissions = get_user_permissions(user_id)
    if category not in user_permissions:
        try:
            bot.answer_callback_query(call.id, "🔒 You're not authorized for this category")
        except Exception:
            pass
        return

    user_category_state[chat_id] = (category, email_list)
    
    try:
        edited_msg = bot.edit_message_text(
            chat_id=chat_id,
            message_id=call.message.message_id,
            text=f"{BotDesign.monitoring_message('multiple emails', category)}\n\n"
                 f"⚡️ Processing {len(email_list)} emails concurrently..."
        )
        
        progress_messages[chat_id] = [edited_msg.message_id]
        
        threading.Thread(target=process_emails, args=(chat_id, call.from_user, email_list, category)).start()
    except Exception:
        new_msg = bot.send_message(
            chat_id,
            f"{BotDesign.monitoring_message('multiple emails', category)}\n\n"
            f"⚡️ Processing {len(email_list)} emails concurrently..."
        )
        
        progress_messages[chat_id] = [new_msg.message_id]
        
        threading.Thread(target=process_emails, args=(chat_id, call.from_user, email_list, category)).start()


def _extract_telegram_retry_after(error, default_seconds=3):
    """Return Telegram flood-wait seconds from an exception when available."""
    try:
        result_json = getattr(error, "result_json", None) or {}
        parameters = result_json.get("parameters", {}) if isinstance(result_json, dict) else {}
        retry_after = parameters.get("retry_after")
        if retry_after is not None:
            return max(1, int(retry_after))
    except Exception:
        pass

    match = re.search(r"retry after (\d+)", str(error), re.IGNORECASE)
    if match:
        try:
            return max(1, int(match.group(1)))
        except Exception:
            pass

    return default_seconds


def _is_telegram_rate_limit(error):
    err = str(error).lower()
    return "too many requests" in err or "retry after" in err or "429" in err


def send_bulk_chat_message(chat_id, text, reply_markup=None, max_retries=6):
    """Send bulk result messages without silently skipping on Telegram flood limits."""
    last_error = None
    for attempt in range(max_retries + 1):
        try:
            return bot.send_message(chat_id, text, reply_markup=reply_markup)
        except Exception as e:
            last_error = e
            if _is_telegram_rate_limit(e) and attempt < max_retries:
                wait_seconds = _extract_telegram_retry_after(e) + 1
                logger.warning(f"Telegram rate limit while sending bulk result; retrying in {wait_seconds}s: {e}")
                time.sleep(wait_seconds)
                continue
            logger.error(f"Failed to send bulk message to {chat_id}: {e}")
            return None
    logger.error(f"Failed to send bulk message to {chat_id} after retries: {last_error}")
    return None


def process_emails(chat_id, from_user, email_list, category):
    """Process multiple emails concurrently and send every result with retry/throttling."""
    results = fetch_emails_concurrently(email_list, category)

    try:
        if chat_id in progress_messages:
            for msg_id in progress_messages[chat_id]:
                try:
                    bot.delete_message(chat_id, msg_id)
                except Exception:
                    pass
            del progress_messages[chat_id]
    except Exception as e:
        logger.error(f"Error deleting messages: {str(e)}")

    found_count = 0
    sent_count = 0
    failed_to_send = []

    # Preserve the same order the user pasted, instead of dict completion order.
    for email in email_list:
        result, fetch_time = results.get(email, ("Error: No result returned for this email.", 0))
        markup = None
        is_found = False

        if "Error:" in result:
            user_message = BotDesign.error_message(result)
        elif "No new" in result or "No relevant" in result:
            user_message, markup = BotDesign.no_email_message(category, email)
        else:
            user_message = BotDesign.result_message(category, email, result, fetch_time)
            is_found = True

        sent_msg = send_bulk_chat_message(chat_id, user_message, reply_markup=markup)
        if sent_msg:
            sent_count += 1
            if is_found:
                found_count += 1
                try:
                    log_user_access(from_user, category, email, fetch_time, user_message)
                except Exception as e:
                    logger.error(f"Failed to log successful access for {email}: {e}")
        else:
            failed_to_send.append(email)

        # Avoid Telegram silently dropping/rate-limiting large bulk result sends.
        time.sleep(0.35)

    if chat_id in user_category_state:
        del user_category_state[chat_id]
    if chat_id in user_email_state:
        del user_email_state[chat_id]

    completion_text = (
        f"✅ Processed {len(email_list)} emails\n"
        f"📤 Sent results: {sent_count}/{len(email_list)}\n"
        f"✅ Found/successful: {found_count}\n"
    )
    if failed_to_send:
        shown = "\n".join([f"• {email}" for email in failed_to_send[:20]])
        extra = len(failed_to_send) - 20
        completion_text += f"\n⚠️ Could not send {len(failed_to_send)} result message(s):\n{shown}"
        if extra > 0:
            completion_text += f"\n• ... and {extra} more"
    completion_text += "\n🔄 Send new emails to search again, or use /start."

    send_bulk_chat_message(chat_id, completion_text, max_retries=6)


# ---------------------------------------------------------------------------
# --- START: NEW FUNCTION TO FIX ERROR ---
# ---------------------------------------------------------------------------

def process_single_retry(chat_id, message_id, from_user, email, category):
    """
    Processes a single email retry attempt and edits the original "not found" message.
    """
    try:
        # 1. Fetch the email
        result, fetch_time = fetch_email_for_account(email, category)
        
        # 2. Determine the new message content and markup
        user_message = ""
        markup = None
        
        if "Error:" in result:
            user_message = BotDesign.error_message(result)
        elif "No new" in result or "No relevant" in result:
            # Still not found, update the message and keep the retry button
            user_message, markup = BotDesign.no_email_message(category, email)
        else:
            # Success!
            user_message = BotDesign.result_message(category, email, result, fetch_time)
            # Log the successful access
            log_user_access(from_user, category, email, fetch_time, user_message)

        # 3. Edit the original message
        try:
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=user_message,
                reply_markup=markup
            )
        except Exception as e:
            # If editing fails (e.g., message too old), send a new one
            logger.warning(f"Failed to edit message {message_id} for retry: {e}. Sending new message.")
            bot.send_message(chat_id, user_message, reply_markup=markup)

    except Exception as e:
        logger.error(f"Fatal error in process_single_retry: {e}")
        try:
            # Send a generic error if the whole process fails
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=BotDesign.error_message(f"An unexpected error occurred: {e}")
            )
        except Exception:
            pass # If editing fails, nothing more we can do

# ---------------------------------------------------------------------------
# --- END: NEW FUNCTION TO FIX ERROR ---
# ---------------------------------------------------------------------------


@bot.callback_query_handler(func=lambda call: call.data.startswith(("retry|", "r|", "rt|")))
def handle_retry_callback(call):
    """Handles the 'Retry Search' button click with pipe separator."""
    try:
        bot.answer_callback_query(call.id, "🔄 Rerunning the search...")
    except Exception:
        pass

    try:
        category, email = None, None
        if call.data.startswith("rt|"):
            from email_bot.messages import RETRY_TOKEN_CACHE
            token = call.data.split("|", 1)[1]
            category, email = RETRY_TOKEN_CACHE.get(token, (None, None))
        elif call.data.startswith("r|"):
            from email_bot.messages import CODE_TO_CATEGORY
            parts = call.data.split("|", 2)
            if len(parts) == 3:
                code, email = parts[1], parts[2]
                category = CODE_TO_CATEGORY.get(code, code)
        else:
            parts = call.data.split("|")
            if len(parts) == 3:
                category, email = parts[1], parts[2]

        if not category or not email:
            bot.answer_callback_query(call.id, "Session expired or invalid retry request", show_alert=True)
            return
            
        chat_id = call.message.chat.id
        user_id = call.from_user.id
        
        if not can_user_access_email(user_id, email):
            bot.answer_callback_query(call.id, "You are not allowed to access this email", show_alert=True)
            return

        if category not in get_user_permissions(user_id):
            bot.answer_callback_query(call.id, "You are not allowed to access this category", show_alert=True)
            return
        
        try:
            bot.edit_message_text(
                chat_id=chat_id,
                message_id=call.message.message_id,
                text=f"🔍 Retrying search for `{email}`...\nPlease wait.",
                reply_markup=None,
                parse_mode="Markdown"
            )
        except Exception:
            bot.send_message(chat_id, f"🔍 Retrying search for `{email}`...\nPlease wait.")

        threading.Thread(target=process_single_retry, args=(chat_id, call.message.message_id, call.from_user, email, category)).start()

    except Exception as e:
        logger.error(f"Error in retry handler: {e}")
        try:
            bot.send_message(call.message.chat.id, "An error occurred during the retry operation.")
        except Exception:
            pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("approve_"))
def approve_user(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 You are not authorized to approve users.", show_alert=True)
        return

    user_id_to_approve = int(call.data.split("_")[1])
    
    # --- NEW CHECK ---
    if user_id_to_approve in APPROVED_USERS:
        try:
            approver_id = APPROVED_USERS[user_id_to_approve].get('approved_by')
            approver_display = get_user_display_name(approver_id) if approver_id else "an admin"
            bot.edit_message_text(
                f"✅ This user has already been approved by {approver_display}.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id
            )
            bot.answer_callback_query(call.id, "Already handled.")
        except Exception as e:
            logger.error(f"Error updating 'already approved' message: {e}")
        return
    # --- END NEW CHECK ---

    approver_id = call.from_user.id

    approval_state[approver_id] = {"target_user": user_id_to_approve, "permissions": []}
    
    markup = types.InlineKeyboardMarkup(row_width=1)

    # Determine which permissions the current admin can grant
    grantable_permissions = []
    if is_super_admin(approver_id):
        # Super admin can grant these AND Verification Code and API Access
        grantable_permissions = ["Household", "Reset", "Login Code", "Verify Email", "TV Login", "Verification Code", "Verification Code After Login", API_ACCESS_PERMISSION]
    elif is_sub_admin(approver_id):
        # Sub admins can only grant permissions THEY have.
        own_permissions = get_user_permissions(approver_id)
        grantable_permissions = list(dict.fromkeys(own_permissions))

    for cat in grantable_permissions:
        markup.add(types.InlineKeyboardButton(f"🔲 {cat}", callback_data=f"grant_perm_{user_id_to_approve}_{cat}"))
    
    markup.add(types.InlineKeyboardButton("✅ Confirm Approval", callback_data=f"confirm_approval_{user_id_to_approve}"))
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_approval"))
    
    user_display = get_user_display_name(user_id_to_approve)

    bot.edit_message_text(
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        text=f"🔑 Approving User: {user_display}\nSelect permissions to grant:",
        reply_markup=markup
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("grant_perm_") or call.data.startswith("revoke_perm_"))
def handle_permission_toggle(call):
    approver_id = call.from_user.id
    if not is_admin(approver_id) or approver_id not in approval_state:
        return
    
    action = "grant" if call.data.startswith("grant_perm_") else "revoke"
    payload = call.data[len(action) + 6:]
    target_user_text, category = payload.split("_", 1)
    target_user = int(target_user_text)

    if not is_super_admin(approver_id) and category not in get_user_permissions(approver_id):
        bot.answer_callback_query(call.id, "You can only grant permissions assigned to you.", show_alert=True)
        return

    current_permissions = approval_state[approver_id]["permissions"]
    
    if action == "grant" and category not in current_permissions:
        current_permissions.append(category)
    elif action == "revoke" and category in current_permissions:
        current_permissions.remove(category)
        
    markup = types.InlineKeyboardMarkup(row_width=1)
    
    grantable_permissions = []
    if is_super_admin(approver_id):
        grantable_permissions = ["Household", "Reset", "Login Code", "Verify Email", "TV Login", "Verification Code", "Verification Code After Login", API_ACCESS_PERMISSION]
    elif is_sub_admin(approver_id):
        own_permissions = get_user_permissions(approver_id)
        grantable_permissions = list(dict.fromkeys(own_permissions))

    for cat in grantable_permissions:
        if cat in current_permissions:
            markup.add(types.InlineKeyboardButton(f"✅ {cat}", callback_data=f"revoke_perm_{target_user}_{cat}"))
        else:
            markup.add(types.InlineKeyboardButton(f"🔲 {cat}", callback_data=f"grant_perm_{target_user}_{cat}"))
            
    markup.add(types.InlineKeyboardButton("✅ Confirm Approval", callback_data=f"confirm_approval_{target_user}"))
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data=f"cancel_approval"))

    # ---------- FIX: Ignore "message is not modified" error ----------
    try:
        bot.edit_message_reply_markup(chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=markup)
    except Exception as e:
        if "message is not modified" in str(e).lower():
            pass  # harmless, ignore
        else:
            raise
    # ----------------------------------------------------------------

    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("confirm_approval_") or call.data == "cancel_approval")
def handle_approval_finalization(call):
    approver_id = call.from_user.id
    if not is_admin(approver_id) or approver_id not in approval_state:
        return

    if call.data == "cancel_approval":
        del approval_state[approver_id]
        bot.edit_message_text("❌ Approval cancelled.", chat_id=call.message.chat.id, message_id=call.message.message_id)
        bot.answer_callback_query(call.id, "Cancelled")
        return

    target_user = int(call.data.split("_")[2])
    permissions = approval_state[approver_id]["permissions"]

    # Verify Email is a default only when the approver is allowed to provide it.
    if (is_super_admin(approver_id) or "Verify Email" in get_user_permissions(approver_id)) and "Verify Email" not in permissions:
        permissions.append("Verify Email")

    # Get cached name if we have it from start command or fetch it
    display_name = get_user_display_name(target_user)

    APPROVED_USERS[target_user] = {
        "permissions": permissions,
        "approved_by": approver_id,
        "name": display_name
    }
    save_approved_users()
    update_user_commands(target_user)

    # If a sub-admin approves, auto-assign the user to them
    if is_sub_admin(approver_id):
        if approver_id not in SUB_ADMIN_ASSIGNMENTS:
            SUB_ADMIN_ASSIGNMENTS[approver_id] = []
        if target_user not in SUB_ADMIN_ASSIGNMENTS[approver_id]:
            SUB_ADMIN_ASSIGNMENTS[approver_id].append(target_user)
        save_sub_admin_assignments()

    del approval_state[approver_id]

    # AUTO-CREATE WEB ACCOUNT FOR APPROVED USER
    display_name = get_user_display_name(target_user)
    web_creds = create_web_account_for_user(target_user, display_name)
    
    try:
        if web_creds['success']:
            # Send approval message with web credentials
            web_url = os.environ.get('PUBLIC_API_URL', 'http://localhost:5000')
            approval_msg = BotDesign.approved_message(
                web_username=web_creds['username'],
                web_password=web_creds['password'],
                web_url=web_url
            )
        else:
            # Web account already existed or error, send normal approval message
            approval_msg = BotDesign.approved_message()
        
        bot.send_message(target_user, approval_msg)
    except Exception as e:
        logger.error(f"Could not send approval message to {target_user}: {e}")

    bot.edit_message_text(
        f"✅ User approved with permissions: {', '.join(permissions)}",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id
    )
    bot.answer_callback_query(call.id, "✅ User approved")
    
    # Notify owner and sub admins about completed approval.
    try:
        approver_display = get_user_display_name(approver_id)
        target_display = get_user_display_name(target_user)
        
        notify_admins(
            f"✅ Approval Completed\n"
            f"Admin: `{approver_display}`\n"
            f"User: `{target_display}`\n"
            f"Permissions: `{', '.join(permissions)}`",
            parse_mode="Markdown",
            include_sub_admins=True
        )
    except Exception as e:
        logger.error(f"Error notifying admins of approval: {e}")

    # Immediately ask which email(s) should be assigned to the newly approved user.
    try:
        prompt_for_email_assignment(call.message.chat.id, target_user, reason="approval")
    except Exception as e:
        logger.error(f"Error prompting for post-approval email assignment: {e}")


@bot.callback_query_handler(func=lambda call: call.data.startswith("disapprove_"))
def disapprove_user(call):
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 You are not authorized to disapprove users.", show_alert=True)
        return

    user_id = int(call.data.split("_")[1])
    
    # --- NEW CHECK ---
    # Check if the user was approved by someone else while this admin was deciding.
    if user_id in APPROVED_USERS:
        try:
            approver_id = APPROVED_USERS[user_id].get('approved_by')
            approver_display = get_user_display_name(approver_id) if approver_id else "an admin"
            bot.edit_message_text(
                f"✅ This user was already approved by {approver_display}. You cannot disapprove them from here.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id
            )
            bot.answer_callback_query(call.id, "Already handled.")
        except Exception as e:
            logger.error(f"Error updating 'already approved on disapprove' message: {e}")
        return
    # --- END NEW CHECK ---
    
    # This logic now correctly handles denying a PENDING request.
    try:
        bot.send_message(
            user_id,
            BotDesign.denied_message()
        )
    except Exception as e:
        logger.error(f"Could not send disapproval message to {user_id}: {e}")
    
    try:
        bot.edit_message_text("❌ User request has been denied.", chat_id=call.message.chat.id, message_id=call.message.message_id)
        bot.answer_callback_query(call.id, "❌ User disapproved")
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("edit_"))
def show_user_permissions(call):
    uid = int(call.data.split("_")[1])
    # Check authorization - super admin can manage anyone, sub-admin only their assigned users
    if is_super_admin(call.from_user.id):
        if uid not in APPROVED_USERS:
            bot.answer_callback_query(call.id, "User not found.", show_alert=True)
            return
    else:
        manageable_users = get_manageable_users(call.from_user.id, include_self=True)
        if uid not in manageable_users:
            bot.answer_callback_query(call.id, "You can only manage your assigned users.", show_alert=True)
            return
        
    buttons = []
    
    # Determine which categories can be edited by the current admin
    editable_cats = []
    if is_super_admin(call.from_user.id):
        # Super admin can grant these to others, AND Verification Code and API Access
        editable_cats = ["Household", "Reset", "Login Code", "Verify Email", "TV Login", "Verification Code", "Verification Code After Login", API_ACCESS_PERMISSION]
    elif is_sub_admin(call.from_user.id):
        # Sub admin can only edit/grant permissions THEY have.
        own_permissions = get_user_permissions(call.from_user.id)
        editable_cats = list(dict.fromkeys(own_permissions))

    current_permissions = get_user_permissions(uid)
    for cat in editable_cats:
        # Prevent sub-admins from editing another admin's permissions
        if is_admin(uid) and call.from_user.id != ADMIN_ID:
            continue
        if cat in current_permissions:
            btn = types.InlineKeyboardButton(
                f"✅ {cat}",  
                callback_data=f"revoke_{uid}_{cat}"
            )
        else:
            btn = types.InlineKeyboardButton(
                f"➕ {cat}",  
                callback_data=f"grant_{uid}_{cat}"
            )
        buttons.append(btn)
    
    markup = types.InlineKeyboardMarkup()
    for i in range(0, len(buttons), 2):
        row = buttons[i:i+2]
        markup.row(*row)
    
    # NEW: Add button for Super Admin to manage a Sub Admin's users
    if is_super_admin(call.from_user.id) and is_sub_admin(uid):
        markup.add(types.InlineKeyboardButton(
            "👤 Assign/Unassign Users",  
            callback_data=f"manage_sub_users_{uid}"
        ))

    # Email management is always possible for manageable users
    markup.add(types.InlineKeyboardButton(
        f"📧 Manage Emails",  
        callback_data=f"manage_emails_{uid}"
    ))
    
    if uid != ADMIN_ID: # Cannot remove super admin
        # Only super admin can remove sub admins
        if is_sub_admin(uid) and not is_super_admin(call.from_user.id):
            pass
        else:
            markup.add(types.InlineKeyboardButton(
                "❌ Remove User",  
                callback_data=f"full_disapprove_{uid}"
            ))

    markup.add(types.InlineKeyboardButton("🔙 Back to Users", callback_data="admin_users"))
    
    try:
        user_display = get_user_display_name(uid)
        permissions_text = ", ".join(current_permissions or ["None"])
        
        email_count = get_user_assigned_emails_count(uid)
        email_info = f"📧 Assigned Emails: {email_count}"
        
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=(
                "💎 **USER PERMISSIONS** 💎\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 **User:** {user_display}\n"
                f"🏷 **ID:** {uid}\n"
                f"{email_info}\n\n"
                f"🔒 **Permissions:** {permissions_text}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
            ),
            reply_markup=markup
        )
    except Exception as e:
        try:
            bot.answer_callback_query(call.id, f"Error: {str(e)}")
        except Exception:
            pass
        logger.error(f"Error showing user permissions: {str(e)}")


@bot.callback_query_handler(func=lambda call: call.data.startswith("full_disapprove_"))
def handle_full_disapprove(call):
    uid = int(call.data.split("_")[2])

    # Security check
    manageable_users = get_manageable_users(call.from_user.id)
    if uid not in manageable_users:
        bot.answer_callback_query(call.id, "🔒 You are not authorized to manage this user.", show_alert=True)
        return
        
    if uid in APPROVED_USERS:
        if not delete_telegram_user_and_assignments(uid):
            bot.answer_callback_query(call.id, "Could not persist user removal.", show_alert=True)
            return
        del APPROVED_USERS[uid]
        save_approved_users()

        # Also remove from any sub admin assignments
        for admin_id in list(SUB_ADMIN_ASSIGNMENTS.keys()):
            if uid in SUB_ADMIN_ASSIGNMENTS[admin_id]:
                SUB_ADMIN_ASSIGNMENTS[admin_id].remove(uid)
        save_sub_admin_assignments()

        if uid in SUB_ADMIN_USERS:
            SUB_ADMIN_USERS.remove(uid)
            save_sub_admin_users()
        
        update_user_commands(uid)
        
        try:
            bot.send_message(
                uid,
                BotDesign.denied_message()
            )
        except Exception as e:
            logger.error(f"Error sending disapproval message: {str(e)}")
    
    try:
        bot.answer_callback_query(call.id, "❌ User removed")
        markup = types.InlineKeyboardMarkup(row_width=2)
        markup.row(
            types.InlineKeyboardButton("🔙 Back to Users", callback_data="admin_users"),
            types.InlineKeyboardButton("🔙 Back to Admin Panel", callback_data="back_to_admin")
        )
        bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text="💎 **USER REMOVED** 💎\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n✅ User has been removed successfully\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━",
            reply_markup=markup
        )
    except Exception:
        pass


@bot.callback_query_handler(func=lambda call: call.data.startswith("grant_"))
def grant_category(call):
    _, uid_str, cat = call.data.split("_")
    uid = int(uid_str)
    
    # Security check
    granter_id = call.from_user.id
    manageable_users = get_manageable_users(granter_id)
    if uid not in manageable_users:
        bot.answer_callback_query(call.id, "🔒 You are not authorized to manage this user.", show_alert=True)
        return
        
    # Check if granter has permission to grant this category
    if not is_super_admin(granter_id) and cat not in get_user_permissions(granter_id):
        bot.answer_callback_query(call.id, "🔒 You cannot grant a permission you don't have.", show_alert=True)
        return
    
    if uid in APPROVED_USERS and cat not in get_user_permissions(uid):
        APPROVED_USERS[uid]['permissions'].append(cat)
        save_approved_users()
        try:
            bot.answer_callback_query(call.id, f"✅ Granted {cat}")
        except Exception:
            pass
        show_user_permissions(call)


@bot.callback_query_handler(func=lambda call: call.data.startswith("revoke_"))
def revoke_category(call):
    _, uid_str, cat = call.data.split("_")
    uid = int(uid_str)

    # Security check
    revoker_id = call.from_user.id
    manageable_users = get_manageable_users(revoker_id)
    if uid not in manageable_users:
        bot.answer_callback_query(call.id, "🔒 You are not authorized to manage this user.", show_alert=True)
        return
        
    if not is_super_admin(revoker_id) and cat not in get_user_permissions(revoker_id):
        bot.answer_callback_query(call.id, "🔒 You can only manage permissions assigned to you.", show_alert=True)
        return

    if uid in APPROVED_USERS and cat in get_user_permissions(uid):
        APPROVED_USERS[uid]['permissions'].remove(cat)
        save_approved_users()
        try:
            bot.answer_callback_query(call.id, f"❌ Revoked {cat}")
        except Exception:
            pass
        show_user_permissions(call)


@bot.callback_query_handler(func=lambda call: call.data.startswith("manage_sub_users_"))
def handle_manage_sub_users_list(call):
    """Handler for Super Admin to assign/unassign users to a Sub Admin."""
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admins only.", show_alert=True)
        return

    sub_admin_id = int(call.data.split("_")[3])
    sub_admin_display = get_user_display_name(sub_admin_id)

    assigned_users = SUB_ADMIN_ASSIGNMENTS.get(sub_admin_id, [])
    
    markup = types.InlineKeyboardMarkup(row_width=1)
    
    # Get all non-admin users
    all_normal_users = [uid for uid in APPROVED_USERS if not is_admin(uid)]

    if not all_normal_users:
        markup.add(types.InlineKeyboardButton("No regular users to assign.", callback_data="no_op"))
    else:
        for user_id in all_normal_users:
            try:
                user_display = get_user_display_name(user_id)
                
                if user_id in assigned_users:
                    markup.add(types.InlineKeyboardButton(f"✅ {user_display}", callback_data=f"unassign_from_sub_{sub_admin_id}_{user_id}"))
                else:
                    markup.add(types.InlineKeyboardButton(f"🔲 {user_display}", callback_data=f"assign_to_sub_{sub_admin_id}_{user_id}"))

            except Exception as e:
                logger.warning(f"Could not fetch info for user {user_id} in assignment list: {e}")

    markup.add(types.InlineKeyboardButton(f"🔙 Back to {sub_admin_display}'s Permissions", callback_data=f"edit_{sub_admin_id}"))

    bot.edit_message_text(
        f"💎 **Manage User Assignments** 💎\nAssign users for Sub Admin `{sub_admin_display}` to manage.",
        chat_id=call.message.chat.id,
        message_id=call.message.message_id,
        reply_markup=markup,
        parse_mode="Markdown"
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith(("assign_to_sub_", "unassign_from_sub_")))
def handle_sub_admin_assignment_toggle(call):
    """Handles the toggling of user assignments for a sub admin."""
    if not is_super_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "🔒 Super Admins only.", show_alert=True)
        return

    parts = call.data.split("_")
    action = parts[0]
    sub_admin_id = int(parts[3])
    target_user_id = int(parts[4])

    # Perform the action
    if action == "assign":
        if sub_admin_id not in SUB_ADMIN_ASSIGNMENTS:
            SUB_ADMIN_ASSIGNMENTS[sub_admin_id] = []
        if target_user_id not in SUB_ADMIN_ASSIGNMENTS[sub_admin_id]:
            SUB_ADMIN_ASSIGNMENTS[sub_admin_id].append(target_user_id)
            bot.answer_callback_query(call.id, "✅ User assigned")
        else:
            bot.answer_callback_query(call.id, "User was already assigned")

    elif action == "unassign":
        if sub_admin_id in SUB_ADMIN_ASSIGNMENTS and target_user_id in SUB_ADMIN_ASSIGNMENTS[sub_admin_id]:
            SUB_ADMIN_ASSIGNMENTS[sub_admin_id].remove(target_user_id)
            bot.answer_callback_query(call.id, "❌ User unassigned")
        else:
            bot.answer_callback_query(call.id, "User was not assigned")
    
    save_sub_admin_assignments()

    # Refresh the list
    call.data = f"manage_sub_users_{sub_admin_id}" # Modify call data to reuse the list handler
    handle_manage_sub_users_list(call)