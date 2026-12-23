"""Expiry-date parsing, email assignment management, sorting, counts, replacement, and access checks.

Loaded by email_bot.main into one shared runtime context.
"""

from email_bot.config import (
    bot, logger, ADMIN_ID, DATE_FORMAT, IST, DEFAULT_EXPIRY_DAYS, STATE_LOCK,
    USER_EMAIL_ASSIGNMENTS, RENEWAL_DECISIONS, expiry_renewal_state,
    _expiry_reminder_thread_started, _expiry_channel_report_last_run_date
)
from email_bot.storage import (
    save_user_email_assignments,
    record_email_renewal_history,
    record_email_renewal_history_bulk,
    save_renewal_decisions,
    # web assignment functions
    WEB_USER_EMAIL_ASSIGNMENTS,
    get_web_user_email_assignments,
    get_web_user_email_expiry,
    set_web_user_email_expiry,
    remove_web_user_email,
    assign_web_user_emails_bulk,
    get_web_user_assigned_emails_with_expired,
    get_web_user_assigned_emails,
    get_all_web_user_email_assignments,
    save_web_user_email_assignments,
    assign_telegram_user_emails_bulk,
    set_telegram_user_email_expiry,
    remove_telegram_user_email,
    replace_telegram_user_email,
)
from email_bot.permissions import get_user_display_name, is_admin
from email_bot.utils import (
    restore_expiry_reminder_from_token,
    get_renewal_decision,
    mark_renewal_decision,
    has_renewal_decision,
    renew_emails_for_user_on_date,
    notify_main_admin,
    send_admin_channel_update_or_owner_fallback,
    send_renewal_prompt_to_user,
    _format_channel_email_lines
)
from telebot import types
import time
import threading
import re
from datetime import datetime, timedelta

_expiry_reminder_thread_started = False
_expiry_reminder_last_run_slot = None
_expiry_channel_report_last_run_date = None

# =============================
# EMAIL ASSIGNMENT MANAGEMENT WITH EXPIRY
# =============================

def today_ist():
    """Return today's date in Asia/Kolkata timezone."""
    return datetime.now(IST).date()


def default_expiry_str(days=DEFAULT_EXPIRY_DAYS):
    """Default subscription expiry: today + exact number of days in IST."""
    return (today_ist() + timedelta(days=days)).strftime(DATE_FORMAT)


def add_exact_subscription_days(expiry_date_text, days=DEFAULT_EXPIRY_DAYS):
    """
    Extend an expiry by an exact day count, not by calendar month.
    Example: 2026-05-25 + 30 days = 2026-06-24.
    """
    return (parse_expiry_date(expiry_date_text) + timedelta(days=days)).strftime(DATE_FORMAT)


def parse_expiry_date(date_text):
    """
    Parse supported expiry date formats into a date object.

    Accepted admin input formats:
        - YYYY-MM-DD  e.g. 2026-06-11
        - DD-MM-YYYY  e.g. 11-06-2026
        - YYYY/MM/DD  e.g. 2026/06/11
        - DD/MM/YYYY  e.g. 11/06/2026

    Internal storage always remains YYYY-MM-DD.
    """
    raw = str(date_text).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%Y/%m/%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid expiry date format: {date_text}")


def normalize_expiry_date(date_text):
    """Return expiry date as YYYY-MM-DD, or None if invalid."""
    try:
        return parse_expiry_date(date_text).strftime(DATE_FORMAT)
    except Exception:
        return None


def is_valid_expiry_date(date_text):
    return normalize_expiry_date(date_text) is not None


def renew_emails_for_user_on_date(user_id, expiry_date_text, admin_user_id=None):
    """Compatibility wrapper for the renewal helper defined in utils.py."""
    from email_bot.utils import renew_emails_for_user_on_date as _renew_emails
    return _renew_emails(user_id, expiry_date_text, admin_user_id=admin_user_id)


def parse_bulk_expiry_updates(input_text):
    """
    Parse pasted bulk expiry data like:
        email@example.com 11-06-2026
        email2@example.com 2026-06-12

    Returns:
        updates: [(email_lower, normalized_yyyy_mm_dd), ...]
        invalid_lines: [line, ...]
    """
    updates = []
    invalid_lines = []

    email_pattern = r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}'
    date_pattern = r'\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})\b'

    for raw_line in str(input_text).splitlines():
        line = raw_line.strip()
        if not line:
            continue

        email_match = re.search(email_pattern, line)
        date_match = re.search(date_pattern, line)

        if not email_match and not date_match:
            continue

        if not email_match or not date_match:
            invalid_lines.append(line)
            continue

        expiry = normalize_expiry_date(date_match.group(0))
        if not expiry:
            invalid_lines.append(line)
            continue

        updates.append((email_match.group(0).lower(), expiry))

    return updates, invalid_lines


def parse_email_replacement_pairs(input_text):
    """
    Parse bulk replacement lines like:
        old@example.com new@example.com
        old2@example.com -> new2@example.com
        old3@example.com, new3@example.com

    Returns:
        replacements: [(old_email_lower, new_email_lower), ...]
        invalid_lines: [line, ...]
    """
    replacements = []
    invalid_lines = []
    email_pattern = r'[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}'

    for raw_line in str(input_text).splitlines():
        line = raw_line.strip()
        if not line:
            continue

        emails = re.findall(email_pattern, line)

        if not emails:
            continue

        if len(emails) < 2:
            invalid_lines.append(line)
            continue

        replacements.append((emails[0].lower(), emails[1].lower()))

    return replacements, invalid_lines


def _user_key(user_id):
    try:
        return int(user_id)
    except Exception:
        return str(user_id)


def _is_web_target(user_id):
    """Return integer web_id if user_id represents a web user (e.g. 'web_2', 'web2'), else None."""
    if user_id is None:
        return None
    if isinstance(user_id, str):
        low = user_id.strip().lower()
        if low.startswith("web_") and low[4:].isdigit():
            return int(low[4:])
        if low.startswith("web") and low[3:].isdigit():
            return int(low[3:])
    return None


def _get_user_email_map(user_id, create=False):
    """
    Return the user's email map as a dict: {email: expiry_date}.

    Always ensures the returned value is a dict, converting old list format
    if necessary. If create=True, creates an empty dict if the user doesn't exist.
    Bidirectionally merges assignments for linked Web and Telegram users when not creating.
    """
    from email_bot import storage

    web_id = _is_web_target(user_id)
    if web_id is not None:
        web_map = dict(get_web_user_email_assignments(web_id))
        if not create:
            linked_tg = storage.get_telegram_id_for_web_user(web_id)
            if linked_tg:
                tg_key = _user_key(linked_tg)
                tg_current = USER_EMAIL_ASSIGNMENTS.get(tg_key, {})
                if isinstance(tg_current, dict):
                    for em, exp in tg_current.items():
                        if em not in web_map:
                            web_map[em] = exp
        return web_map

    key = _user_key(user_id)
    current = USER_EMAIL_ASSIGNMENTS.get(key)

    # If no entry exists
    if current is None:
        if create:
            USER_EMAIL_ASSIGNMENTS[key] = {}
            return USER_EMAIL_ASSIGNMENTS[key]
        linked_web = storage.get_web_user_id_for_telegram_id(key)
        if linked_web is not None:
            return dict(get_web_user_email_assignments(linked_web))
        return {}

    # If it's a list (old format), convert to dict with default expiry
    if isinstance(current, list):
        new_map = {
            str(email).strip().lower(): default_expiry_str()
            for email in current
            if str(email).strip()
        }
        USER_EMAIL_ASSIGNMENTS[key] = new_map
        save_user_email_assignments()
        current = new_map

    # If it's already a dict, return it
    if isinstance(current, dict):
        if not create:
            linked_web = storage.get_web_user_id_for_telegram_id(key)
            if linked_web is not None:
                web_map = get_web_user_email_assignments(linked_web)
                if web_map:
                    merged = dict(current)
                    for em, exp in web_map.items():
                        if em not in merged:
                            merged[em] = exp
                    return merged
        return current

    # If it's something else (invalid), reset to empty dict
    logger.warning(f"Invalid email assignment format for user {key}, resetting to empty dict.")
    USER_EMAIL_ASSIGNMENTS[key] = {}
    save_user_email_assignments()
    return {}


def _email_expiry_sort_key(user_id, email):
    """Sort emails by expiry date first, then email address. Invalid/missing dates go last."""
    email_lower = str(email).strip().lower()
    expiry = get_user_email_expiry(user_id, email_lower)
    normalized_expiry = normalize_expiry_date(expiry)

    if normalized_expiry:
        try:
            expiry_sort_value = parse_expiry_date(normalized_expiry)
        except Exception:
            expiry_sort_value = datetime.max.date()
    else:
        expiry_sort_value = datetime.max.date()

    return (expiry_sort_value, email_lower)


def sort_user_emails_by_expiry(user_id, emails):
    """Return emails in clean expiry-date order: oldest/expired first, newest later."""
    return sorted(list(emails or []), key=lambda email: _email_expiry_sort_key(user_id, email))


def get_user_assigned_emails_with_expired(user_id):
    """Get all emails assigned to a user, including expired ones."""
    web_id = _is_web_target(user_id)
    if web_id is not None:
        return sort_user_emails_by_expiry(user_id, get_web_user_assigned_emails_with_expired(web_id))
    return sort_user_emails_by_expiry(user_id, _get_user_email_map(user_id).keys())


def get_user_email_expiry(user_id, email):
    email_lower = str(email).strip().lower()
    web_id = _is_web_target(user_id)
    if web_id is not None:
        return get_web_user_email_expiry(web_id, email_lower)
    return _get_user_email_map(user_id).get(email_lower)


def set_user_email_expiry(user_id, email, expiry_date):
    from email_bot import storage
    email_lower = str(email).strip().lower()
    expiry_date = normalize_expiry_date(expiry_date)
    if not expiry_date:
        return False

    web_id = _is_web_target(user_id)
    if web_id is not None:
        if email_lower in get_web_user_email_assignments(web_id):
            return set_web_user_email_expiry(web_id, email_lower, expiry_date)
        linked_tg = storage.get_telegram_id_for_web_user(web_id)
        if linked_tg and email_lower in USER_EMAIL_ASSIGNMENTS.get(_user_key(linked_tg), {}):
            return set_telegram_user_email_expiry(linked_tg, email_lower, expiry_date)
        return set_web_user_email_expiry(web_id, email_lower, expiry_date)

    key = _user_key(user_id)
    old_expiry = get_user_email_expiry(user_id, email_lower)

    # Check if assigned to Telegram directly
    if key in USER_EMAIL_ASSIGNMENTS and email_lower in USER_EMAIL_ASSIGNMENTS[key]:
        if not set_telegram_user_email_expiry(user_id, email_lower, expiry_date):
            return False
        if old_expiry != expiry_date:
            record_email_renewal_history(user_id, email_lower, old_expiry, expiry_date, action="expiry_update")
        return True

    # Check if assigned to linked Web user
    linked_web = storage.get_web_user_id_for_telegram_id(key)
    if linked_web is not None:
        if set_web_user_email_expiry(linked_web, email_lower, expiry_date):
            if old_expiry != expiry_date:
                record_email_renewal_history(user_id, email_lower, old_expiry, expiry_date, action="expiry_update")
            return True

    return False


def is_expiry_date_expired(expiry_date_text):
    """Single source of truth for expiry status.

    An email is *expired* only when its expiry date is **strictly before**
    today (IST). An email whose expiry date is today (or in the future) is
    still considered *active*.

    Returns ``True`` if the (raw) expiry date string represents an expired
    email, ``False`` otherwise. Unparseable/empty values are treated as
    expired (safe default: hide from "active" listings).
    """
    raw = expiry_date_text
    if not raw or not str(raw).strip():
        return True
    try:
        return parse_expiry_date(raw) < today_ist()
    except Exception:
        return True


def is_user_email_expired(user_id, email):
    expiry = get_user_email_expiry(user_id, email)
    return is_expiry_date_expired(expiry)


def assign_emails_to_user_bulk(user_id, assignments, allow_duplicates=False):
    """Assign many emails and persist once instead of rewriting storage per email.

    ``assignments`` accepts ``(email, expiry_date)`` pairs. Invalid entries are
    returned separately and existing assignments are left unchanged.
    """
    normalized = []
    invalid = []
    seen = set()

    for item in assignments or []:
        try:
            raw_email, raw_expiry = item
        except (TypeError, ValueError):
            invalid.append(str(item))
            continue

        email_lower = str(raw_email).strip().lower()
        expiry = normalize_expiry_date(raw_expiry) if raw_expiry is not None else default_expiry_str()
        if not email_lower or not expiry:
            invalid.append(email_lower or str(raw_email))
            continue
        if email_lower in seen:
            continue
        seen.add(email_lower)
        normalized.append((email_lower, expiry))

    if not normalized:
        return [], [], invalid

    web_id = _is_web_target(user_id)
    if web_id is not None:
        added, already_assigned, storage_invalid = assign_web_user_emails_bulk(
            web_id, normalized, allow_duplicates=allow_duplicates
        )
    else:
        added, already_assigned, storage_invalid = assign_telegram_user_emails_bulk(
            user_id, normalized, allow_duplicates=allow_duplicates
        )
    invalid.extend(storage_invalid)

    if added:
        record_email_renewal_history_bulk(
            [(user_id, email, None, expiry) for email, expiry in added],
            action="assign",
        )

    return added, already_assigned, invalid


def assign_email_to_user(user_id, email, expiry_date=None):
    """Assign one email to a user; retained for compatibility."""
    expiry_date = expiry_date or default_expiry_str()
    added, _already, _invalid = assign_emails_to_user_bulk(user_id, [(email, expiry_date)])
    return bool(added)


def remove_email_from_user(user_id, email):
    """Remove an email from a user, synchronizing across linked accounts."""
    from email_bot import storage
    email_lower = str(email).strip().lower()
    web_id = _is_web_target(user_id)
    if web_id is not None:
        res = remove_web_user_email(web_id, email_lower)
        linked_tg = storage.get_telegram_id_for_web_user(web_id)
        if linked_tg:
            remove_telegram_user_email(linked_tg, email_lower)
        return res

    key = _user_key(user_id)
    res = remove_telegram_user_email(user_id, email_lower)
    linked_web = storage.get_web_user_id_for_telegram_id(key)
    if linked_web is not None:
        remove_web_user_email(linked_web, email_lower)
    return res


def get_user_assigned_emails_count(user_id):
    """Get count of all emails assigned to user, including expired ones."""
    web_id = _is_web_target(user_id)
    if web_id is not None:
        return len(get_web_user_assigned_emails_with_expired(web_id))
    return len(_get_user_email_map(user_id))


def get_emails_for_expiry_date(user_id, target_date_str):
    """Return emails for a user that expire on the given date string (YYYY-MM-DD)."""
    target = str(target_date_str).strip()
    matched = []
    web_id = _is_web_target(user_id)
    email_map = get_web_user_email_assignments(web_id) if web_id is not None else _get_user_email_map(user_id)
    for email, expiry in email_map.items():
        normalized = normalize_expiry_date(expiry)
        if normalized == target:
            matched.append(email)
    return matched


def get_user_expiring_tomorrow_emails(user_id):
    """Return this user's emails that expire tomorrow in IST."""
    tomorrow_str = (today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    return get_emails_for_expiry_date(user_id, tomorrow_str)


def get_user_expiring_tomorrow_count(user_id):
    """Get count of emails expiring tomorrow for a user."""
    return len(get_user_expiring_tomorrow_emails(user_id))


def format_user_email_expiry_summary(user_id):
    """Build a compact expiry summary for user/admin assignment messages."""
    web_id = _is_web_target(user_id)
    if web_id is not None:
        return web_format_user_email_expiry_summary(web_id)
    from email_bot.messages import get_user_assigned_emails
    tomorrow_str = (today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    total_assigned = get_user_assigned_emails_count(user_id)
    active_count = len(get_user_assigned_emails(user_id))
    expired_count = max(total_assigned - active_count, 0)
    expiring_tomorrow_count = get_user_expiring_tomorrow_count(user_id)

    return (
        "📊 **Email Summary**\n"
        f"• Total Assigned: `{total_assigned}`\n"
        f"• Active: `{active_count}`\n"
        f"• Expired: `{expired_count}`\n"
        f"• Expiring Tomorrow ({tomorrow_str}): `{expiring_tomorrow_count}`"
    )


def replace_user_email(user_id, old_email, new_email, allow_duplicates=False):
    """
    Deletes old_email and inserts new_email with the exact same expiration date.
    """
    old_email = str(old_email).strip().lower()
    new_email = str(new_email).strip().lower()

    if not old_email or not new_email or old_email == new_email:
        return False

    web_id = _is_web_target(user_id)
    if web_id is not None:
        from email_bot.storage import replace_web_user_email
        res = replace_web_user_email(web_id, old_email, new_email, allow_duplicates=allow_duplicates)
        return bool(res[0]) if isinstance(res, tuple) else bool(res)

    return replace_telegram_user_email(user_id, old_email, new_email, allow_duplicates=allow_duplicates)


# ==============================================================================
# WEB USER EMAIL ASSIGNMENT WRAPPERS (delegates to storage)
# ==============================================================================

def web_assign_emails_to_user_bulk(web_user_id, assignments):
    """Assign multiple emails to a web user. Delegates to storage."""
    return assign_web_user_emails_bulk(web_user_id, assignments)


def web_remove_email_from_user(web_user_id, email):
    """Remove an email from a web user."""
    return remove_web_user_email(web_user_id, email)


def web_set_user_email_expiry(web_user_id, email, expiry_date):
    """Set expiry date for a web user's email."""
    return set_web_user_email_expiry(web_user_id, email, expiry_date)


def web_get_user_assigned_emails_with_expired(web_user_id):
    """Get all emails (including expired) for a web user."""
    return get_web_user_assigned_emails_with_expired(web_user_id)


def web_get_user_email_expiry(web_user_id, email):
    """Get expiry date for a web user's email."""
    return get_web_user_email_expiry(web_user_id, email)


def web_get_user_assigned_emails(web_user_id):
    """Get non‑expired emails for a web user."""
    return get_web_user_assigned_emails(web_user_id)


def web_get_user_assigned_emails_count(web_user_id):
    """Count all emails assigned to a web user (including expired)."""
    return len(get_web_user_assigned_emails_with_expired(web_user_id))


def web_format_user_email_expiry_summary(web_user_id):
    """Build expiry summary for a web user."""
    from email_bot.messages import get_user_assigned_emails  # only works for telegram, so we need custom
    total_assigned = web_get_user_assigned_emails_count(web_user_id)
    active = web_get_user_assigned_emails(web_user_id)
    active_count = len(active)
    expired_count = total_assigned - active_count
    # Tomorrow expiring
    tomorrow_str = (today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    expiring_tomorrow = [
        email for email, expiry in get_web_user_email_assignments(web_user_id).items()
        if normalize_expiry_date(expiry) == tomorrow_str
    ]
    return (
        "📊 **Email Summary**\n"
        f"• Total Assigned: `{total_assigned}`\n"
        f"• Active: `{active_count}`\n"
        f"• Expired: `{expired_count}`\n"
        f"• Expiring Tomorrow ({tomorrow_str}): `{len(expiring_tomorrow)}`"
    )


# ==============================================================================
# AUTOMATED RENEWAL REMINDERS / CALLBACKS
# ==============================================================================

def send_expiry_reminders_for_today(slot_label=None):
    """
    Sends reminders for emails expiring exactly tomorrow (today + 1 day in IST).
    Example: if today is 2026-05-26 IST, only 2026-05-27 emails are sent.
    Runs twice per IST date by slot, and repeats only if the user/admin has not responded.
    """
    global _expiry_reminder_last_run_slot, _expiry_channel_report_last_run_date

    today = today_ist()
    now = datetime.now(IST)
    slot_label = slot_label or ("morning" if now.hour < 15 else "evening")
    slot_key = f"{today.strftime(DATE_FORMAT)}:{slot_label}"

    if _expiry_reminder_last_run_slot == slot_key:
        return

    _expiry_reminder_last_run_slot = slot_key

    if _expiry_channel_report_last_run_date != today:
        from email_bot.utils import send_admin_channel_expiring_today_report
        send_admin_channel_expiring_today_report()
        _expiry_channel_report_last_run_date = today

    target_date = today + timedelta(days=1)
    target_date_str = target_date.strftime(DATE_FORMAT)

    for user_id, email_map in list(USER_EMAIL_ASSIGNMENTS.items()):
        if not isinstance(email_map, dict):
            continue

        if has_renewal_decision(user_id, target_date_str):
            continue

        reason = "second_reminder" if slot_label == "evening" else "reminder"
        send_renewal_prompt_to_user(user_id, target_date_str, reason=reason, force=False)

    # Also send to web users who have linked their Telegram account
    from email_bot import storage
    web_users = storage.list_web_users()
    for w_user in web_users:
        tg_id = w_user.get('telegram_id')
        if not tg_id:
            continue
        web_target = f"web_{w_user['id']}"
        if has_renewal_decision(web_target, target_date_str):
            continue
        w_emails = storage.get_web_user_email_assignments(w_user['id'])
        expiring = [em for em, exp in w_emails.items() if normalize_expiry_date(exp) == target_date_str]
        if expiring:
            reason = "second_reminder" if slot_label == "evening" else "reminder"
            send_renewal_prompt_to_user(web_target, target_date_str, reason=reason, force=False, chat_id=tg_id)


def _seconds_until_next_reminder_slot_ist():
    """Return seconds until next reminder slot: 10:00 AM or 8:00 PM IST."""
    now = datetime.now(IST)
    slots = [(10, 0, "morning"), (20, 0, "evening")]

    candidates = []
    for hour, minute, label in slots:
        run_time = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if run_time <= now:
            run_time += timedelta(days=1)
        candidates.append((run_time, label))

    next_run, label = min(candidates, key=lambda item: item[0])
    return max(1, int((next_run - now).total_seconds())), label


def expiry_reminder_loop():
    while True:
        try:
            sleep_seconds, slot_label = _seconds_until_next_reminder_slot_ist()
            time.sleep(sleep_seconds)
            send_expiry_reminders_for_today(slot_label=slot_label)
            time.sleep(60)
        except Exception as e:
            logger.error(f"Expiry reminder loop error: {e}")
            time.sleep(300)


def start_expiry_reminder_thread():
    global _expiry_reminder_thread_started

    if _expiry_reminder_thread_started:
        return

    thread = threading.Thread(target=expiry_reminder_loop, daemon=True)
    thread.start()

    _expiry_reminder_thread_started = True
    logger.info("Started expiry reminder thread. Daily check times: 10:00 AM and 8:00 PM IST.")


@bot.callback_query_handler(func=lambda call: call.data.startswith("expiry_renew_yes|") or call.data.startswith("expiry_renew_no|"))
def handle_expiry_renewal_callback(call):
    # Import here to break circular dependency with messages
    from email_bot.messages import get_user_assigned_emails

    try:
        action, token = call.data.split("|", 1)
    except ValueError:
        bot.answer_callback_query(call.id, "Invalid renewal request.", show_alert=True)
        return

    reminder = expiry_renewal_state.pop(token, None) or restore_expiry_reminder_from_token(token)

    if not reminder:
        bot.answer_callback_query(
            call.id,
            "This renewal request expired. Please contact admin.",
            show_alert=True
        )
        return

    user_id = reminder.get("user_id")
    emails = list(reminder.get("emails") or [])
    reminder_expiry_date = reminder.get("expiry_date")
    restored_from_token = reminder.get("restored_from_token", False)

    is_authorized = (call.from_user.id == user_id)
    if not is_authorized and isinstance(user_id, str):
        web_id = _is_web_target(user_id)
        if web_id is not None:
            from email_bot import storage
            w_user = storage.get_web_user_by_id(web_id)
            if w_user and w_user.get("telegram_id"):
                try:
                    is_authorized = (int(w_user["telegram_id"]) == call.from_user.id)
                except (ValueError, TypeError):
                    pass

    if not is_authorized and not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "This renewal is not for you.", show_alert=True)
        return

    user_display = get_user_display_name(user_id)

    existing_decision = get_renewal_decision(user_id, reminder_expiry_date)

    if action == "expiry_renew_yes":
        if existing_decision and existing_decision.get("status") in ("renewed", "admin_renewed"):
            bot.answer_callback_query(call.id, "Already renewed.", show_alert=True)
            bot.edit_message_text(
                "✅ Already Renewed\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"Your email(s) expiring on {reminder_expiry_date} were already renewed "
                f"on {existing_decision.get('updated_at', 'earlier')}.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id
            )
            return

        renewed_lines, skipped_lines = renew_emails_for_user_on_date(user_id, reminder_expiry_date)

        if renewed_lines:
            bot.answer_callback_query(call.id, "Renewed for 30 more days ✅")
            bot.edit_message_text(
                "✅ Renewal Confirmed\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Your email subscription has been extended by exactly 30 days.\n\n"
                + "\n".join(renewed_lines),
                chat_id=call.message.chat.id,
                message_id=call.message.message_id
            )

            owner_message = (
                "🔃 Renewal Requested\n"
                f"User: {user_display} ({user_id})\n"
                "Status: Renewed for exactly 30 days\n\n"
                + "\n".join(renewed_lines)
            )
            if skipped_lines:
                owner_message += "\n\nSkipped:\n" + "\n".join(skipped_lines)
            if restored_from_token:
                owner_message += "\n\n😇 Recovered after restart using saved expiry data."

            notify_main_admin(owner_message)
            send_admin_channel_update_or_owner_fallback(owner_message.replace("Renewal Requested", "Renewal Update"))

        else:
            active_emails = get_user_assigned_emails(user_id)
            if active_emails:
                bot.answer_callback_query(call.id, "Already renewed.", show_alert=True)
                bot.edit_message_text(
                    "✅ Already Renewed\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "Your emails are already active and do not need renewal at this time.",
                    chat_id=call.message.chat.id,
                    message_id=call.message.message_id
                )
                notify_main_admin(
                    f"ℹ️ Stale Renewal Click\n"
                    f"User: {user_display} ({user_id})\n"
                    f"Reminder expiry date: {reminder_expiry_date or 'N/A'}\n"
                    "User already has active emails, so renewal was not needed."
                )
                return

            no_match_message = (
                "⚠️ Renewal Clicked But Nothing Was Renewed\n"
                f"User: {user_display} ({user_id})\n"
                f"Reminder expiry date: {reminder_expiry_date or 'N/A'}\n"
                "Reason: No matching valid email expiry was found in saved data."
            )
            notify_main_admin(no_match_message)
            send_admin_channel_update_or_owner_fallback(no_match_message)
            bot.answer_callback_query(call.id, "No valid email found to renew.", show_alert=True)

    else:  # expiry_renew_no
        if existing_decision and existing_decision.get("status") in ("renewed", "admin_renewed"):
            bot.answer_callback_query(call.id, "Already renewed.", show_alert=True)
            bot.edit_message_text(
                "✅ Already Renewed\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "Your emails were already renewed earlier.",
                chat_id=call.message.chat.id,
                message_id=call.message.message_id
            )
            return

        bot.answer_callback_query(call.id, "Okay, it will expire normally.")

        email_text = _format_channel_email_lines(emails) if emails else "   • No matching emails found in saved data"
        if reminder_expiry_date:
            mark_renewal_decision(user_id, reminder_expiry_date, "declined", emails=emails, by_user_id=call.from_user.id)

        bot.edit_message_text(
            "❌ Renewal Declined\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "No changes were made. Your email(s) will expire on the current date.",
            chat_id=call.message.chat.id,
            message_id=call.message.message_id
        )

        owner_message = (
            "❌ Renewal Declined\n"
            f"User: {user_display} ({user_id})\n"
            "Status: User chose NOT to renew\n"
            f"Reminder expiry date: {reminder_expiry_date or 'N/A'}\n\n"
            "Emails:\n"
            + email_text
        )
        if restored_from_token:
            owner_message += "\n\n😇 Recovered after restart using saved expiry data."

        notify_main_admin(owner_message)
        send_admin_channel_update_or_owner_fallback(owner_message.replace("Renewal Declined", "Renewal Update - Declined"))

# =============================
# END OF FILE
# =============================