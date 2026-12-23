from email_bot.config import bot, logger, EMAILS_PER_MANAGEMENT_PAGE
from email_bot.permissions import is_super_admin, get_user_display_name, get_user_email_counts, filter_user_emails
from telebot import types
import time

# No top-level imports from expiry

def chunk_lines(lines, header="", footer="", max_chars=3600):
    """Split long line lists into Telegram-safe text chunks."""
    chunks = []
    current = header or ""
    for line in lines:
        addition = ("\n" if current else "") + str(line)
        if len(current) + len(addition) > max_chars:
            if current:
                chunks.append(current)
            current = str(line)
        else:
            current += addition
    if footer:
        addition = ("\n" if current else "") + footer
        if len(current) + len(addition) > max_chars:
            if current:
                chunks.append(current)
            current = footer
        else:
            current += addition
    if current:
        chunks.append(current)
    return chunks


def format_email_lines_grouped_by_date(user_id, emails, max_items=None, markdown=True, include_status=True, numbered=False, start_index=1):
    """Return email lines grouped under their expiry date headers, one email per line."""
    from email_bot.expiry import sort_user_emails_by_expiry, get_user_email_expiry, is_user_email_expired

    emails = sort_user_emails_by_expiry(user_id, emails)
    if max_items is not None:
        emails = emails[:max_items]

    grouped = {}
    order = []
    for idx, email in enumerate(emails, start=start_index):
        expiry = get_user_email_expiry(user_id, email) or "N/A"
        if expiry not in grouped:
            grouped[expiry] = []
            order.append(expiry)

        status = "❌ Expired" if is_user_email_expired(user_id, email) else "✅ Active"
        email_text = f"`{email}`" if markdown else str(email)
        prefix = f"{idx}. " if numbered else "• "
        line = f"{prefix}{email_text}"
        if include_status:
            line += f" — {status}"
        grouped[expiry].append(line)

    lines = []
    for expiry in order:
        if lines:
            lines.append("")
        lines.append(f"🗓 {expiry}")
        lines.extend(grouped[expiry])
    return lines


def format_user_email_lines(user_id, emails, max_items=None, markdown=True):
    """Format emails grouped by expiry date with one email per line."""
    return format_email_lines_grouped_by_date(
        user_id,
        emails,
        max_items=max_items,
        markdown=markdown,
        include_status=True,
        numbered=False
    )


def send_full_email_list(chat_id, user_id, title="🧾 Full Assigned Email List", emails=None, parse_mode="Markdown"):
    """Send a full date-wise email list in chunks so 100+ emails are visible."""
    from email_bot.expiry import sort_user_emails_by_expiry, get_user_assigned_emails_with_expired

    emails = sort_user_emails_by_expiry(user_id, emails if emails is not None else get_user_assigned_emails_with_expired(user_id))
    if not emails:
        bot.send_message(chat_id, f"{title}\n━━━━━━━━━━━━━━━━━━━━\nNo emails found.")
        return

    lines = format_user_email_lines(user_id, emails, markdown=(parse_mode == "Markdown"))
    chunks = chunk_lines(
        lines,
        header=f"{title}\n━━━━━━━━━━━━━━━━━━━━\nUser: `{get_user_display_name(user_id)}` ({user_id})\nTotal: `{len(emails)}`\n",
        max_chars=3400
    )
    for chunk in chunks:
        bot.send_message(chat_id, chunk, parse_mode=parse_mode)
        time.sleep(0.1)


def get_user_assigned_emails(user_id):
    """Get list of non-expired emails assigned to a user, sorted by expiry date."""
    from email_bot.expiry import is_user_email_expired, sort_user_emails_by_expiry, get_user_assigned_emails_with_expired

    active_emails = [
        email
        for email in get_user_assigned_emails_with_expired(user_id)
        if not is_user_email_expired(user_id, email)
    ]
    return sort_user_emails_by_expiry(user_id, active_emails)


def get_user_assigned_emails_with_expired(user_id):
    """Get all assigned emails, including expired ones, sorted by expiry date."""
    from email_bot.expiry import get_user_assigned_emails_with_expired as _assigned

    return _assigned(user_id)


def can_user_access_email(user_id, email):
    """Check if user is allowed to access this email and it is not expired."""
    from email_bot.expiry import is_user_email_expired, get_user_assigned_emails_with_expired

    if is_super_admin(user_id):
        return True

    email_lower = str(email).strip().lower()
    assigned = {e.lower() for e in get_user_assigned_emails_with_expired(user_id)}

    if email_lower not in assigned:
        return False

    return not is_user_email_expired(user_id, email_lower)


EXPIRY_FILTER_LABELS = {
    "all": "All",
    "active": "✅ Active",
    "expired": "❌ Expired",
    "tomorrow": "⏳ Expiring Tomorrow",
    "next7": "🗓 Expiring in 7 Days"
}


# =============================
# DESIGN SYSTEM
# =============================
CATEGORY_COMPACT_CODES = {
    "Household": "hh",
    "Reset": "rs",
    "Login Code": "lc",
    "Verification Code": "vc",
    "Verification Code After Login": "vca",
    "Verify Email": "ve",
    "TV Login": "tv",
}
CODE_TO_CATEGORY = {v: k for k, v in CATEGORY_COMPACT_CODES.items()}
RETRY_TOKEN_CACHE = {}

def make_retry_callback_data(category, email):
    cat_code = CATEGORY_COMPACT_CODES.get(category, category)
    compact_data = f"r|{cat_code}|{email}"
    if len(compact_data.encode('utf-8')) <= 64:
        return compact_data
    import secrets
    token = secrets.token_hex(6)
    RETRY_TOKEN_CACHE[token] = (category, email)
    if len(RETRY_TOKEN_CACHE) > 500:
        for k in list(RETRY_TOKEN_CACHE.keys())[:100]:
            RETRY_TOKEN_CACHE.pop(k, None)
    return f"rt|{token}"

class BotDesign:
    EMOJI_MAP = {
        "Household": "◆ ",
        "Reset": "◄ ",
        "Login Code": "≡ ",
        "Verification Code": "● ",
        "Verification Code After Login": "🔐 ",
        "Verify Email": "✓ ",
        "TV Login": "► ",
        "email": "✉ ",
        "time": "⏲ ",
        "success": "✓ ",
        "error": "✗ ",
        "warning": "⚠ ",
        "info": "ℹ ",
        "search": "◈ ",
        "lock": "◆ ",
        "user": "● ",
        "approve": "✓ ",
        "deny": "✗ ",
        "restart": "↻ ",
        "backup": "⬇ ",
        "assign": "→ ",
        "remove": "✗ "
    }
    
    @staticmethod
    def header(text):
        return f"💫 {text.upper()} 💫"
    
    @staticmethod
    def divider():
        return "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬"
    
    @staticmethod
    def bottom_divider():
        return "▗▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▖"
    
    @staticmethod
    def luxury_divider():
        return "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
    
    @classmethod
    def welcome_message(cls):
        return (
            f"{cls.header('Netflix Access Bot')}\n"
            f"{cls.divider()}\n"
            f"{cls.EMOJI_MAP['lock']} This bot helps you securely access Netflix authentication emails"
        )

    @classmethod
    def my_accounts_message(cls, emails):
        """Generates the message for a user viewing their own accounts."""
        if not emails:
            return (
                f"{cls.header('My Accounts')}\n"
                f"{cls.divider()}\n"
                "📭 No emails are currently assigned to you.\n"
                "Please contact an admin to get access.\n"
                f"{cls.bottom_divider()}"
            )
        
        email_list = "\n".join([f"📧 `{email}`" for email in emails])
        
        return (
            f"{cls.header('My Accounts')}\n"
            f"{cls.divider()}\n"
            f"{email_list}\n"
            f"{cls.divider()}\n"
            f"🔢 Total Assigned: {len(emails)}\n"
            f"{cls.bottom_divider()}"
        )
    
    @classmethod
    def admin_panel_main(cls, user_id):
        """Generates the admin panel text based on user level with live metrics."""
        is_super = is_super_admin(user_id)
        from email_bot import storage, expiry, permissions
        from datetime import timedelta
        import os

        # Gather metrics in scope
        if is_super:
            manageable_tg = list(storage.APPROVED_USERS.keys())
        else:
            manageable_tg = permissions.get_manageable_users(user_id, include_self=True)

        tg_user_count = len(manageable_tg)

        try:
            conn = storage.get_db_connection()
            rows = conn.execute("SELECT id, approved, telegram_id FROM web_users").fetchall()
            conn.close()
            web_users = [{'id': r[0], 'approved': bool(r[1]), 'telegram_id': r[2]} for r in rows]
        except Exception:
            web_users = []

        if is_super:
            web_user_count = len(web_users)
            pending_count = sum(1 for w in web_users if not w.get('approved'))
            for uid, info in storage.APPROVED_USERS.items():
                if isinstance(info, dict) and not info.get('approved', True):
                    pending_count += 1
        else:
            visible_web = [w for w in web_users if w.get('telegram_id') in manageable_tg]
            web_user_count = len(visible_web)
            pending_count = 0

        total_emails = 0
        active_emails = 0
        expired_emails = 0
        tomorrow_emails = 0

        today = expiry.today_ist()
        tomorrow_str = (today + timedelta(days=1)).strftime("%Y-%m-%d")

        for u in manageable_tg:
            assigned = storage.get_user_assigned_emails_with_expired(u)
            for m in assigned:
                total_emails += 1
                if expiry.is_user_email_expired(u, m):
                    expired_emails += 1
                else:
                    active_emails += 1
                exp_date = storage.get_user_email_expiry(u, m)
                if exp_date == tomorrow_str:
                    tomorrow_emails += 1

        pending_alert = f" ⚠️ **({pending_count} pending!)**" if pending_count > 0 else ""
        expired_alert = f" ⚠️ **({expired_emails} expired!)**" if expired_emails > 0 else ""

        panel_text = (
            "💎 **CONTROL ROOM & ADMIN PANEL** 💎\n"
            f"{cls.luxury_divider()}\n"
            "📊 **Live Overview Metrics:**\n"
            f"   • 👥 **Users:** {tg_user_count} Telegram | {web_user_count} Web\n"
            f"   • ⏳ **Pending Approvals:** {pending_count}{pending_alert}\n"
            f"   • 📧 **Assigned Emails:** {total_emails}\n"
            f"   • ✅ **Active:** {active_emails} | ❌ **Expired:** {expired_emails}{expired_alert}\n"
            f"   • ⏳ **Expiring Tomorrow:** {tomorrow_emails}\n"
            f"{cls.divider()}\n"
            "💫 **Quick Management Actions:**\n"
            "   • Tap buttons below to inspect users or emails\n"
            "   • Approve/manage accounts and assign emails\n"
            "   • Use `/stats` command anytime for full status\n\n"
        )

        if is_super:
            panel_text += (
                "👑 **Admin Controls:**\n"
                "   • Manage Sub-Admins & Permissions\n"
                "   • System Broadcast & Backup\n\n"
            )

        panel_text += (
            f"{cls.luxury_divider()}\n"
            "◆◇◆ Status: **ACTIVE** | Control Room: **ONLINE** ◆◇◆"
        )
        return panel_text
    
    @classmethod
    def monitoring_message(cls, email, category):
        name = {
            "Household": "Household",
            "Reset": "Password Reset",
            "Login Code": "Sign-in Code",
            "Verification Code": "Verification Code (10min window)",
            "Verification Code After Login": "Verification Code After Login (15min window)",
            "Verify Email": "Email Verification",
            "TV Login": "TV Login Link (15min window)"
        }.get(category, category)
        
        return (
            f"{cls.header('Monitoring Activated')}\n"
            f"{cls.divider()}\n"
            f"🔍 Searching for {name} emails\n"
            f"📧 {email}\n"
            f"🔍 Scanning last emails..."
        )
    
    @classmethod
    def result_message(cls, category, email, data, fetch_time):
        emoji = cls.EMOJI_MAP.get(category, "✉️")
        name = {
            "Household": "HOUSEHOLD",
            "Reset": "RESET",
            "Login Code": "LOGIN CODE",
            "Verification Code": "VERIFICATION CODE",
            "Verification Code After Login": "VERIFICATION CODE AFTER LOGIN",
            "Verify Email": "VERIFY EMAIL",
            "TV Login": "TV LOGIN LINK"
        }.get(category, category)
        
        return (
            f"{cls.header(f'{name} Found')}\n"
            f"{cls.divider()}\n"
            f"{emoji} For {email}\n"
            f"{data}\n"
            f"{cls.bottom_divider()}\n"
            f"⏱️ Fetched in {fetch_time:.2f}s\n"
            "This result is secured and encrypted"
        )
    
    @classmethod
    def no_email_message(cls, category, email):
        """Generates the 'not found' message and a retry button."""
        name = {
            "Household": "Household",
            "Reset": "Password Reset",
            "Login Code": "Sign-in Code",
            "Verification Code": "Verification Code",
            "Verification Code After Login": "Verification Code After Login",
            "Verify Email": "Email Verification",
            "TV Login": "TV Login Link"
        }.get(category, category)

        text = (
            f"{cls.header('Email Not Found')}\n"
            f"{cls.divider()}\n"
            f"⚠️ Please check:\n"
            f"• Ensure you requested a new {name} for\n"
            f"  `{email}`\n"
            f"• Try again in a few seconds\n"
            f"{cls.bottom_divider()}\n"
            f"😇 If issues persist, contact support"
        )
        
        markup = types.InlineKeyboardMarkup()
        retry_button = types.InlineKeyboardButton(
            "🔄 Retry Search",  
            callback_data=make_retry_callback_data(category, email)
        )
        markup.add(retry_button)

        return text, markup
    
    @classmethod
    def error_message(cls, error):
        return (
            f"{cls.header('System Error')}\n"
            f"{cls.divider()}\n"
            f"❌ Technical Issue:\n"
            f"{error}\n"
            f"{cls.bottom_divider()}\n"
            f"😇 This incident has been reported to admins"
        )
    
    @classmethod
    def access_request(cls, full_name, username, user_id):
        display_name = f"@{username}" if username and username != "N/A" else full_name
        return (
            f"{cls.header('Access Request')}\n"
            f"{cls.divider()}\n"
            f"👤 User: {display_name}\n"
            f"🔢 ID: {user_id}\n"
            f"{cls.bottom_divider()}\n"
            f"😇 Review and approve access"
        )
    
    @classmethod
    def approved_message(cls, web_username=None, web_password=None, web_url="http://localhost:5000"):
        """
        Message sent when a user is approved.
        If web credentials provided, includes web dashboard access info.
        """
        if web_username and web_password:
            return (
                f"{cls.header('✅ Access Approved!')}\n"
                f"{cls.divider()}\n"
                f"🎉 You're now approved to use our service!\n\n"
                f"📱 **Telegram Access:**\n"
                f"• Use /start command\n"
                f"• Search emails anytime\n\n"
                f"🌐 **Web Dashboard Access:**\n"
                f"• URL: {web_url}\n"
                f"• Username: `{web_username}`\n"
                f"• Password: `{web_password}`\n\n"
                f"⚠️ **Important:**\n"
                f"• Change your web password immediately after first login\n"
                f"• Keep credentials secure\n"
                f"• Use the web dashboard to view emails and manage your account\n"
                f"{cls.bottom_divider()}\n"
                f"❓ Need help? Contact your admin"
            )
        else:
            # Fallback message without web credentials
            return (
                f"{cls.header('Access Granted')}\n"
                f"{cls.divider()}\n"
                f"✅ You can now use the bot\n"
                "• Commands available: /start\n"
                "• Supported categories: All\n"
                f"{cls.bottom_divider()}\n"
                f"😇 Contact support for help"
            )
    
    @classmethod
    def denied_message(cls):
        return (
            f"{cls.header('Access Denied')}\n"
            f"{cls.divider()}\n"
            f"❌ Your request to use the bot was not approved\n"
            f"{cls.bottom_divider()}\n"
            f"😇 Contact admin for more information"
        )
    
    @classmethod
    def category_choice(cls, email):
        return (
            f"{cls.header('Select Category')}\n"
            f"{cls.divider()}\n"
            f"📧 For email: {email}\n"
            "Choose what you need:"
        )
    
    @classmethod
    def broadcast_preview(cls, message, user_count):
        if message.startswith("[IMAGE BROADCAST]"):
            actual_message = message.replace("[IMAGE BROADCAST]\n", "")
            return (
                "💎 **IMAGE BROADCAST PREVIEW** 💎\n"
                f"{cls.luxury_divider()}\n"
                f"👤 **Recipients:** {user_count} users\n"
                "🖼 **Type:** Image with caption\n"
                f"📝 **Caption Preview:**\n{actual_message}\n"
                f"{cls.luxury_divider()}\n"
                "◆◇◆ Confirm to send this broadcast? ◆◇◆"
            )
        else:
            return (
                "💎 **BROADCAST PREVIEW** 💎\n"
                f"{cls.luxury_divider()}\n"
                f"👤 **Recipients:** {user_count} users\n"
                f"📝 **Message Preview:**\n{message}\n"
                f"{cls.luxury_divider()}\n"
                "◆◇◆ Confirm to send this broadcast? ◆◇◆"
            )
    
    @classmethod
    def broadcast_complete(cls, message, total_users, successful, failed):
        success_rate = (successful / max(total_users, 1)) * 100
        return (
            "💎 **BROADCAST COMPLETE** 💎\n"
            f"{cls.luxury_divider()}\n"
            "📊 **Statistics:**\n"
            f"   • Total Users: {total_users}\n"
            f"   • Delivered: **{successful}** ✅\n"
            f"   • Failed: **{failed}** ❌\n"
            f"   • Success Rate: **{success_rate:.1f}%**\n"
            f"{cls.luxury_divider()}\n"
            "◆◇◆ Message sent successfully ◆◇◆"
        )
    
    @classmethod
    def admin_promotion_message(cls, display_name, user_id):
        return (
            "💎 **SUB ADMIN PROMOTION** 💎\n"
            f"{cls.luxury_divider()}\n"
            f"👤 **User:** {display_name}\n"
            f"🔢 **ID:** {user_id}\n"
            "👑 **New Role:** Sub Admin\n"
            f"{cls.luxury_divider()}\n"
            "◆◇◆ Sub Admin privileges granted ◆◇◆"
        )
    
    @classmethod
    def admin_list_message(cls, admins_info):
        return (
            "💎 **ADMIN HIERARCHY** 💎\n"
            f"{cls.luxury_divider()}\n"
            f"👑 **Super Admin:** {admins_info['super_admin']}\n\n"
            f"🔑 **Sub Admins:**\n{admins_info['sub_admins']}\n"
            f"{cls.luxury_divider()}\n"
            f"◆◇◆ Total Admins: **{admins_info['total']}** ◆◇◆"
        )
    
    @classmethod
    def backup_success_message(cls, backup_files):
        return (
            "💎 **DATA BACKUP COMPLETE** 💎\n"
            f"{cls.luxury_divider()}\n"
            "✅ Successfully backed up user data\n"
            "📦 Files backed up:\n"
            f"{chr(10).join([f'   • {f}' for f in backup_files])}\n"
            f"{cls.luxury_divider()}\n"
            "◆◇◆ Backup completed successfully ◆◇◆"
        )
    
    @classmethod
    def user_email_assignment_message(cls, display_name, user_id, assigned_emails, page=0, per_page=EMAILS_PER_MANAGEMENT_PAGE, filter_key="all", search_query=None, overall_total=None):
        """Generate paginated email assignment message grouped by expiry date."""
        from email_bot.expiry import sort_user_emails_by_expiry, get_user_assigned_emails_count

        assigned_emails = sort_user_emails_by_expiry(user_id, assigned_emails)
        filtered_total = len(assigned_emails)
        overall_total = get_user_assigned_emails_count(user_id) if overall_total is None else overall_total
        total_pages = max(1, (filtered_total + per_page - 1) // per_page)
        page = max(0, min(int(page or 0), total_pages - 1))
        start = page * per_page
        end = start + per_page

        if assigned_emails:
            displayed_emails = assigned_emails[start:end]
            lines = format_email_lines_grouped_by_date(
                user_id,
                displayed_emails,
                markdown=False,
                include_status=True,
                numbered=False,
                start_index=start + 1
            )
            email_list = "\n".join(lines)
        else:
            email_list = "   • No emails found for this filter"

        showing_text = "0 of 0" if filtered_total == 0 else f"{start + 1}-{min(end, filtered_total)} of {filtered_total}"
        counts = get_user_email_counts(user_id)
        filter_label = EXPIRY_FILTER_LABELS.get(str(filter_key or "all"), "All")
        search_line = f"\n🔎 Search: {search_query}" if search_query else ""

        return (
            "💎 EMAIL ASSIGNMENTS 💎\n"
            f"{cls.luxury_divider()}\n"
            f"👤 User: {display_name}\n"
            f"🔢 ID: {user_id}\n"
            f"📧 Total Emails: {overall_total}\n"
            f"✅ Active: {counts['active']} | ❌ Expired: {counts['expired']}\n"
            f"🧰 Filter: {filter_label}{search_line}\n"
            f"📄 Page: {page + 1}/{total_pages} | Showing: {showing_text}\n\n"
            f"🧾 Email List:\n{email_list}\n"
            f"{cls.luxury_divider()}\n"
            "◆◇◆ Manage Email assignments ◆◇◆"
        )


# =============================
# UTILITY FUNCTIONS
# =============================