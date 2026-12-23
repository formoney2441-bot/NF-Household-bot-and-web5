"""CHANGELOG:
- Added resilience against intermittent ConnectionResetError(104) and transient socket drops.
- Implemented `_send_with_retry` with exponential backoff (min(8, 1.5^attempt) + uniform(0, 0.5)),
  max 3 attempts, errno extraction, chat_id targeting, and recursion protection.
- Fixed critical cascading nested <tg-emoji> tag bug via single-pass compiled regex substitution.
- Added comprehensive Markdown-to-HTML conversion supporting *, **, _, `code`, ```pre```, and [link](url).
- Protected existing HTML tag attributes (href, src) and code blocks from emoji corruption.
- Added explicit module-level imports for html, re, and telebot.types.
- Fixed emoji dictionary conflicts (🟢, 🔴, 📅, 📋, 🆔) and normalized Unicode variation selectors (\ufe0f).
- Fixed positional parameter handling for media captions and edit message text.
- Enhanced _plain_text_from_html fallback to thoroughly strip all HTML tags.
- Added module-level observability counters `send_connection_errors` and `send_retries`.

Premium custom emoji IDs, HTML conversion, and safe TeleBot send/edit patch.

Loaded by email_bot.main into one shared runtime context.
"""
import html
import os
import random
import re
import time
import threading
import logging
import requests
import urllib3

try:
    from telebot import types
except ImportError:
    types = globals().get("types")

logger = globals().get("logger") or logging.getLogger("email_bot_runtime")


# ==============================================================================
# PREMIUM CUSTOM EMOJI SUPPORT
# ==============================================================================
# Telegram custom emojis must be sent through HTML entities like:
# <tg-emoji emoji-id="..."></tg-emoji>
#
# IMPORTANT:
# If your Telegram Premium subscription ended, keep USE_PREMIUM_EMOJI=false.
# This makes the bot use normal Unicode emoji everywhere, including inline buttons.
# Set USE_PREMIUM_EMOJI=true only when you want premium custom emoji in messages.
# Set USE_PREMIUM_INLINE_BUTTONS=true only when your Telegram/Bot API stack supports
# custom emoji button icons and you personally want them.


def _env_bool(name, default=False):
    """Read boolean environment toggles safely."""
    value = os.getenv(name)
    if value is None:
        return bool(default)
    return str(value).strip().lower() in {"1", "true", "yes", "on", "enable", "enabled"}


# Default is NORMAL emoji mode because many users do not have Telegram Premium.
# Railway: set these in Service -> Variables.
USE_PREMIUM_EMOJI = _env_bool("USE_PREMIUM_EMOJI", False)
USE_PREMIUM_INLINE_BUTTONS = _env_bool("USE_PREMIUM_INLINE_BUTTONS", False) and USE_PREMIUM_EMOJI

PREMIUM_EMOJI_IDS = {
    # Category & Action Emojis
    "🏠": "5416041192905265756",      # Household
    "🔑": "5413395871008058098",      # Reset / Key
    "🔢": "5226513232549664618",      # Login Code / Numbers
    "🗝": "5332353471674856771",      # Verification Code (uses same as key)
    "✅": "5325538810275055890",      # Success / Verify Email
    "📧": "5368554037320900698",      # Email
    "⏱️": "5981043230160981261",      # Timer / Time
    "❌": "5215204871422093648",      # Error / Deny
    "⚠️": "5213181173026533794",      # Warning
    "😇": "5382039770773859523",      # Info
    "🔍": "5348399448017871250",      # Search
    "🔒": "5030643469513655027",      # Lock
    "👤": "5447352900357475747",      # User
    "👍": "5363920802695617184",      # Approve
    "👎": "5465672808480649181",      # Deny
    "🔄": "5346269127059196142",      # Restart / Refresh
    "📦": "5445267414562389170",      # Backup (using trash can ID as fallback)
    "📝": "5253451288905006321",      # Assign / Write
    "🗑️": "5445267414562389170",      # Remove / Delete
    "💎": "5235630047959727475",      # Diamond / Luxury
    "👑": "5433758796289685818",      # Crown / Super Admin
    "💫": "5348181392528253881",      # Spark / Header
    "📭": "5352896944496728039",      # Empty Mail
    "✍️": "5258500400918587241",      # Typing / Write
    "🗓": "5413879192267805083",      # Calendar
    "⏳": "5386367538735104399",      # Hourglass
    "🧰": "5087236462571685895",      # Tools
    "📄": "5406830248991932820",      # Page / Document
    "🔎": "5429571366384842791",      # Search 2
    "🌂": "5388583647370565067",      # Umbrella (unused but kept)
    "📊": "5190806721286657692",      # Chart / Statistics
    "🔙": "5352759161945867747",      # Back
    "⬅️": "4972453139463537420",      # Left Arrow
    "➡️": "4969851488793788974",      # Right Arrow
    "🎯": "5256131095094652290",      # Target
    "📥": "5443127283898405358",      # Inbox
    "✏️": "5956143844457189176",      # Edit
    "🔃": "5346269127059196142",      # Refresh (same as restart)
    "🔲": "5465607653826776914",      # Square / Checkbox
    "➕": "5298954496016138169",      # Plus / Add
    "➖": "5301240299085906131",      # Minus / Remove
    "📤": "5445355530111437729",      # Send
    "📢": "4967957395331351254",      # Announce / Broadcast
    "🖼": "5033108527338488459",      # Image
    "✉️": "5913236481220022288",      # Letter / Mail
    "🧾": "5444856076954520455",      # Receipt / Clipboard
    "🔔": "5242628160297641831",      # Bell / Notification
    "⚡️": "5258203794772085854",      # Bolt / Fast
    "📀": "5373330964372004748",      # DVD / TV Login
    "⏰": "5213349767672769194",      # Alarm / Clock
    "⚙️": "5877260593903177342",      # Gear / Settings
    "😀": "6030536685228397928",      # Smile (unused but kept)
    "⏭️": "4969851488793788974",      # Skip / Next (uses right arrow)
    "📅": "5413879192267805083",      # Date (uses calendar)
    "📋": "5444856076954520455",      # Clipboard (uses receipt)
    "🟢": "5447644880824181073",      # Green Circle (warning/circle ID)
    "🔴": "5215204871422093648",      # Red Circle (error ID)
    "◀️": "4972453139463537420",      # Left Triangle (uses left arrow)
    "▶️": "4969851488793788974",      # Right Triangle (uses right arrow)
    "🆔": "5253451288905006321",      # ID / Tag (mapped to assign/write ID)

    # =========================================================================
    # USER PREMIUM EMOJI SLOTS
    # Paste your Telegram Premium Emoji ID between the quotes for each emoji.
    # If left empty (""), the bot will automatically fall back to standard Unicode.
    # =========================================================================
    "🌐": "",                          # Web Users Management (Web / Globe)
    "👥": "5447352900357475747",      # Bot Users Management (Default: user ID fallback)
    "🛡️": "",                         # Security / Sensitive Permissions / Verification
    "🪪": "5253451288905006321",      # Web ID / Identity Card
    "✨": "5348181392528253881",      # Sparkles / Clean
    "🚪": "",                          # Logout / Leave
    # =========================================================================
}

# Close replacements for emojis that existed in the bot but were not provided as
# standalone premium IDs.
PREMIUM_EMOJI_ALIASES = {
    "✨": "💫",
    "🔁": "🔃",
    "🔐": "🗝",
    "📺": "📀",
    "💾": "📦",
    "📨": "✉️",
    "👥": "👤",
    "🔗": "🔑",
    "🔓": "🔒",
    "ℹ️": "😇",
    "ℹ": "😇",
}

# Master mapping from emoji character (and variants without \ufe0f) to (emoji_id, visual_char)
_EMOJI_TO_TAG_DATA = {}

# 1. Direct IDs take primary precedence
for _char, _eid in PREMIUM_EMOJI_IDS.items():
    _EMOJI_TO_TAG_DATA[_char] = (_eid, _char)
    _base = _char.replace("\ufe0f", "")
    if _base != _char and _base not in _EMOJI_TO_TAG_DATA:
        _EMOJI_TO_TAG_DATA[_base] = (_eid, _char)

# 2. Aliases for characters not already directly mapped
for _alias, _target in PREMIUM_EMOJI_ALIASES.items():
    if _target in PREMIUM_EMOJI_IDS and _alias not in _EMOJI_TO_TAG_DATA:
        _eid = PREMIUM_EMOJI_IDS[_target]
        _EMOJI_TO_TAG_DATA[_alias] = (_eid, _target)
        _base = _alias.replace("\ufe0f", "")
        if _base != _alias and _base not in _EMOJI_TO_TAG_DATA:
            _EMOJI_TO_TAG_DATA[_base] = (_eid, _target)

_PREMIUM_EMOJI_KEYS = sorted(_EMOJI_TO_TAG_DATA.keys(), key=len, reverse=True)
_EMOJI_PATTERN = re.compile("|".join(re.escape(k) for k in _PREMIUM_EMOJI_KEYS))


def _tg_emoji(emoji_char):
    """Return a Telegram premium custom emoji HTML tag for a supported emoji."""
    data = _EMOJI_TO_TAG_DATA.get(emoji_char)
    if not data:
        return html.escape(emoji_char)
    emoji_id, visual_char = data
    if not emoji_id:
        return html.escape(visual_char)
    return f'<tg-emoji emoji-id="{emoji_id}">{html.escape(visual_char)}</tg-emoji>'


def _upgrade_emoji_to_premium(html_text):
    """Replace supported Unicode emojis with <tg-emoji> tags in a single pass without nesting or mangling tags."""
    if not html_text:
        return html_text

    def _replace_match(m):
        return _tg_emoji(m.group(0))

    # Tokenize by HTML tags: <...>
    # Matches any tag including attributes: e.g. <a href="...">, <tg-emoji ...>, </code>
    tokens = re.split(r'(</?[a-zA-Z0-9_-]+(?:(?:\s+[^>]*)|)>)', str(html_text))
    in_protected_tag = 0  # tracks nesting in <tg-emoji>, <code>, <pre>
    result = []

    for token in tokens:
        if token.startswith("<") and token.endswith(">"):
            tag_match = re.match(r'</?([a-zA-Z0-9_-]+)', token)
            if tag_match:
                tag_name = tag_match.group(1).lower()
                if tag_name in ("tg-emoji", "code", "pre"):
                    if token.startswith("</"):
                        in_protected_tag = max(0, in_protected_tag - 1)
                    elif not token.endswith("/>"):
                        in_protected_tag += 1
            result.append(token)
        else:
            if in_protected_tag == 0:
                result.append(_EMOJI_PATTERN.sub(_replace_match, token))
            else:
                result.append(token)

    return "".join(result)


def _markdown_to_html(text):
    """Convert Markdown formatting (*bold*, **bold**, `code`, ```pre```, [link](url)) to Telegram HTML."""
    if not text:
        return text

    # 1. Protect code blocks ```...```
    code_blocks = []
    def _save_cb(m):
        code_blocks.append(f"<pre><code>{html.escape(m.group(1))}</code></pre>")
        return f"\x00CB{len(code_blocks)-1}\x00"
    text = re.sub(r'```(?:[a-zA-Z0-9_+-]*\n)?(.*?)```', _save_cb, str(text), flags=re.DOTALL)

    # 2. Protect inline code `...`
    inline_codes = []
    def _save_ic(m):
        inline_codes.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00IC{len(inline_codes)-1}\x00"
    text = re.sub(r'`([^`\n]+)`', _save_ic, text)

    # 3. Escape HTML in regular text
    text = html.escape(text)

    # 4. Links: [text](url) -> <a href="url">text</a>
    text = re.sub(r'\[([^\]\n]+)\]\((https?://[^\)\s]+|tg://[^\)\s]+)\)', r'<a href="\2">\1</a>', text)

    # 5. Bold: **bold** and *bold*
    text = re.sub(r'\*\*([^*\n]+)\*\*', r'<b>\1</b>', text)
    text = re.sub(r'(?<![a-zA-Z0-9])\*([^*\n]+)\*(?![a-zA-Z0-9])', r'<b>\1</b>', text)

    # 6. Italic: _italic_ (avoid matching snake_case words like user_id or chat_id)
    text = re.sub(r'(?<![a-zA-Z0-9])_([^_\n]+)_(?![a-zA-Z0-9])', r'<i>\1</i>', text)

    # 7. Restore protected inline code and code blocks
    for i, code in enumerate(inline_codes):
        text = text.replace(f"\x00IC{i}\x00", code)
    for i, block in enumerate(code_blocks):
        text = text.replace(f"\x00CB{i}\x00", block)

    return text


_basic_markdown_to_html = _markdown_to_html


def premium_emoji_html(text, parse_mode=None):
    """Prepare outgoing text/caption as Telegram HTML with premium emoji entities."""
    if text is None:
        return text

    if not USE_PREMIUM_EMOJI:
        return str(text)

    raw_text = str(text)
    mode = str(parse_mode or "").lower()

    if mode == "html":
        return _upgrade_emoji_to_premium(raw_text)

    if mode in {"markdown", "markdownv2"}:
        html_text = _markdown_to_html(raw_text)
        return _upgrade_emoji_to_premium(html_text)

    escaped = html.escape(raw_text)
    return _upgrade_emoji_to_premium(escaped)


# Friendly names for custom emojis. These are optional; the bot also auto-detects
# the leading Unicode emoji in existing InlineKeyboardButton labels.
PREMIUM_EMOJIS = {
    "home": ("🏠", "5416041192905265756"),
    "key": ("🔑", "5413395871008058098"),
    "numbers": ("🔢", "5226513232549664618"),
    "key2": ("🗝", "5413395871008058098"),
    "success": ("✅", "5325538810275055890"),
    "email": ("📧", "5368554037320900698"),
    "timer": ("⏱️", "5981043230160981261"),
    "error": ("❌", "5215204871422093648"),
    "warning": ("⚠️", "5213181173026533794"),
    "info": ("😇", "5382039770773859523"),
    "search": ("🔍", "5348399448017871250"),
    "lock": ("🔒", "5030643469513655027"),
    "user": ("👤", "5447352900357475747"),
    "approve": ("👍", "5363920802695617184"),
    "deny": ("👎", "5465672808480649181"),
    "restart": ("🔄", "5346269127059196142"),
    "tv": ("📀", "5373330964372004748"),
    "write": ("📝", "5253451288905006321"),
    "delete": ("🗑️", "5445267414562389170"),
    "diamond": ("💎", "5235630047959727475"),
    "crown": ("👑", "5433758796289685818"),
    "spark": ("💫", "5348181392528253881"),
    "empty_mail": ("📭", "5352896944496728039"),
    "typing": ("✍️", "5258500400918587241"),
    "calendar": ("🗓", "5413879192267805083"),
    "hourglass": ("⏳", "5386367538735104399"),
    "tools": ("🧰", "5087236462571685895"),
    "page": ("📄", "5406830248991932820"),
    "search2": ("🔎", "5429571366384842791"),
    "umbrella": ("🌂", "5388583647370565067"),
    "chart": ("📊", "5190806721286657692"),
    "back": ("🔙", "5352759161945867747"),
    "left": ("⬅️", "4972453139463537420"),
    "right": ("➡️", "4969851488793788974"),
    "target": ("🎯", "5256131095094652290"),
    "inbox": ("📥", "5443127283898405358"),
    "edit": ("✏️", "5956143844457189176"),
    "refresh": ("🔃", "5346269127059196142"),
    "square": ("🔲", "5465607653826776914"),
    "plus": ("➕", "5298954496016138169"),
    "minus": ("➖", "5301240299085906131"),
    "send": ("📤", "5445355530111437729"),
    "announce": ("📢", "4967957395331351254"),
    "image": ("🖼", "5033108527338488459"),
    "letter": ("✉️", "5913236481220022288"),
    "receipt": ("🧾", "5444856076954520455"),
    "bell": ("🔔", "5242628160297641831"),
    "bolt": ("⚡️", "5258203794772085854"),
    "star": ("💫", "5348181392528253881"),
    "clock": ("⏰", "5213349767672769194"),
    "gear": ("⚙️", "5877260593903177342"),
    "smile": ("😀", "6030536685228397928"),
    "skip": ("⏭️", "4969851488793788974"),
    "clipboard": ("📋", "5444856076954520455"),
    "date": ("📅", "5413879192267805083"),
    "green": ("🟢", "5447644880824181073"),
    "red": ("🔴", "5215204871422093648"),
    "left_triangle": ("◀️", "4972453139463537420"),
    "right_triangle": ("▶️", "4969851488793788974"),
    "backup": ("📦", "5445267414562389170"),  # Using trash can as fallback
}


def pe(name, fallback_name="star"):
    """Return premium emoji HTML by friendly name, or Unicode fallback when disabled."""
    fallback, emoji_id = PREMIUM_EMOJIS.get(str(name), PREMIUM_EMOJIS[fallback_name])
    if not USE_PREMIUM_EMOJI:
        return fallback
    return f'<tg-emoji emoji-id="{html.escape(str(emoji_id), quote=True)}">{html.escape(fallback)}</tg-emoji>'


def pe_id(name, fallback_name="star"):
    """Return only custom_emoji_id. Use this for inline button icons."""
    return str(PREMIUM_EMOJIS.get(str(name), PREMIUM_EMOJIS[fallback_name])[1])


def premium_button(text, *, emoji=None, style=None, **kwargs):
    """Create an InlineKeyboardButton. Premium icons are optional via env toggle."""
    if USE_PREMIUM_INLINE_BUTTONS and emoji:
        kwargs["icon_custom_emoji_id"] = pe_id(emoji)
    if USE_PREMIUM_INLINE_BUTTONS and style:
        kwargs["style"] = style
    button_cls = getattr(types, "InlineKeyboardButton", None)
    if button_cls is None:
        try:
            from telebot import types as _telebot_types
            button_cls = _telebot_types.InlineKeyboardButton
        except Exception:
            pass
    return button_cls(text, **kwargs)


def _plain_text_from_html(text):
    """Fallback text if Telegram rejects HTML parsing for any reason."""
    if text is None:
        return text
    # Unwrap <tg-emoji ...>content</tg-emoji> to inner visual emoji
    cleaned = re.sub(r'<tg-emoji[^>]*>(.*?)</tg-emoji>', r'\1', str(text), flags=re.DOTALL)
    # Strip all remaining HTML tags
    cleaned = re.sub(r'<[^>]+>', '', cleaned)
    return html.unescape(cleaned)


def _extract_leading_premium_emoji(button_text):
    """Return (custom_emoji_id, cleaned_text) for inline keyboard labels."""
    if button_text is None:
        return None, button_text

    text_value = str(button_text)
    leading_spaces = len(text_value) - len(text_value.lstrip())
    prefix = text_value[:leading_spaces]
    stripped = text_value[leading_spaces:]

    for emoji_char in _PREMIUM_EMOJI_KEYS:
        if stripped.startswith(emoji_char):
            data = _EMOJI_TO_TAG_DATA.get(emoji_char)
            if not data:
                return None, button_text
            emoji_id, visual_char = data
            if not emoji_id:
                return None, button_text
            cleaned = stripped[len(emoji_char):].lstrip()
            if not cleaned:
                cleaned = visual_char
            return emoji_id, prefix + cleaned

    return None, button_text


# ==============================================================================
# OUTGOING SEND RESILIENCE & RETRY HELPER
# ==============================================================================
send_connection_errors = 0
send_retries = 0

RETRYABLE_SEND_EXCEPTIONS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.ReadTimeout,
    urllib3.exceptions.ProtocolError,
    ConnectionResetError,
)

_in_retry_context = threading.local()


def _extract_errno(exc: BaseException):
    """Extract errno from an exception, including nested causes or args."""
    if hasattr(exc, "errno") and exc.errno is not None:
        return exc.errno
    for attr in ("__cause__", "__context__"):
        inner = getattr(exc, attr, None)
        if inner and hasattr(inner, "errno") and inner.errno is not None:
            return inner.errno
    if getattr(exc, "args", None):
        for arg in exc.args:
            if isinstance(arg, tuple):
                for sub in arg:
                    if hasattr(sub, "errno") and sub.errno is not None:
                        return sub.errno
            elif hasattr(arg, "errno") and arg.errno is not None:
                return arg.errno
    return None


def _is_retryable_send_error(exc: BaseException) -> bool:
    """Check if exception is a retryable network/socket error."""
    if isinstance(exc, RETRYABLE_SEND_EXCEPTIONS):
        return True
    for attr in ("__cause__", "__context__"):
        inner = getattr(exc, attr, None)
        if inner and isinstance(inner, RETRYABLE_SEND_EXCEPTIONS):
            return True
    if getattr(exc, "args", None):
        for arg in exc.args:
            if isinstance(arg, tuple):
                for sub in arg:
                    if isinstance(sub, RETRYABLE_SEND_EXCEPTIONS):
                        return True
            elif isinstance(arg, RETRYABLE_SEND_EXCEPTIONS):
                return True
    return False


def _extract_chat_id(args, kwargs) -> str:
    """Safely extract target chat_id for logging without leaking message text."""
    if "chat_id" in kwargs:
        return str(kwargs["chat_id"])
    if args:
        first = args[0]
        if isinstance(first, (int, str)) and str(first).lstrip("-").isdigit():
            return str(first)
        if len(args) > 1 and isinstance(args[1], (int, str)) and str(args[1]).lstrip("-").isdigit():
            return str(args[1])
    return "unknown"


def _resilient_send(fn, *args, **kwargs):
    """Execute a send function with exponential backoff and jitter on transient connection errors."""
    global send_connection_errors, send_retries

    if getattr(_in_retry_context, "active", False):
        return fn(*args, **kwargs)

    _in_retry_context.active = True
    try:
        max_attempts = 3
        last_exc = None
        for attempt in range(1, max_attempts + 1):
            try:
                return fn(*args, **kwargs)
            except Exception as e:
                if not _is_retryable_send_error(e):
                    raise
                last_exc = e
                send_connection_errors += 1
                errno_val = _extract_errno(e)
                chat_id = _extract_chat_id(args, kwargs)

                if attempt < max_attempts:
                    send_retries += 1
                    sleep_time = min(8.0, 1.5 ** attempt) + random.uniform(0, 0.5)
                    logger.warning(
                        f"Send attempt {attempt}/{max_attempts} failed for chat_id={chat_id}: "
                        f"{type(e).__name__}(errno={errno_val}): {repr(e)}. "
                        f"Retrying in {sleep_time:.2f}s..."
                    )
                    time.sleep(sleep_time)
                else:
                    logger.error(
                        f"Send attempt {attempt}/{max_attempts} failed permanently for chat_id={chat_id}: "
                        f"{type(e).__name__}(errno={errno_val}): {repr(e)}"
                    )
                    raise last_exc
    finally:
        _in_retry_context.active = False


# Alias for backward compatibility
_send_with_retry = _resilient_send


def install_premium_emoji_patch(bot_instance):
    """Patch common TeleBot send/edit methods so bot messages can use premium emoji."""
    if not USE_PREMIUM_EMOJI:
        logger.info("Premium emoji disabled: using normal Unicode emoji in messages/captions.")
        return

    original_send_message = bot_instance.send_message
    original_edit_message_text = bot_instance.edit_message_text
    original_send_photo = bot_instance.send_photo
    original_send_document = bot_instance.send_document

    def patched_send_message(chat_id, text, *args, **kwargs):
        if kwargs.pop("disable_premium_emoji", False) or kwargs.get("entities"):
            return _resilient_send(original_send_message, chat_id, text, *args, **kwargs)

        original_parse_mode = kwargs.get("parse_mode")
        html_text = premium_emoji_html(text, original_parse_mode)
        kwargs["parse_mode"] = "HTML"
        try:
            return _resilient_send(original_send_message, chat_id, html_text, *args, **kwargs)
        except Exception as e:
            if "parse" in str(e).lower() or "entity" in str(e).lower() or "bad request" in str(e).lower():
                logger.warning(f"Premium emoji HTML failed for send_message; falling back to plain text: {e}")
                kwargs.pop("parse_mode", None)
                return _resilient_send(original_send_message, chat_id, _plain_text_from_html(html_text), *args, **kwargs)
            raise

    def patched_edit_message_text(*args, **kwargs):
        if kwargs.pop("disable_premium_emoji", False) or kwargs.get("entities"):
            return _resilient_send(original_edit_message_text, *args, **kwargs)

        args = list(args)
        if args:
            text = args[0]
            original_parse_mode = args[4] if len(args) > 4 else kwargs.get("parse_mode")
            html_text = premium_emoji_html(text, original_parse_mode)
            args[0] = html_text
            if len(args) > 4:
                args[4] = "HTML"
            else:
                kwargs["parse_mode"] = "HTML"
        else:
            text = kwargs.get("text")
            original_parse_mode = kwargs.get("parse_mode")
            html_text = premium_emoji_html(text, original_parse_mode)
            kwargs["text"] = html_text
            kwargs["parse_mode"] = "HTML"

        try:
            return _resilient_send(original_edit_message_text, *args, **kwargs)
        except Exception as e:
            if "parse" in str(e).lower() or "entity" in str(e).lower() or "bad request" in str(e).lower():
                logger.warning(f"Premium emoji HTML failed for edit_message_text; falling back to plain text: {e}")
                if len(args) > 4:
                    args[4] = None
                else:
                    kwargs.pop("parse_mode", None)
                if args:
                    args[0] = _plain_text_from_html(html_text)
                else:
                    kwargs["text"] = _plain_text_from_html(html_text)
                return _resilient_send(original_edit_message_text, *args, **kwargs)
            raise

    def patched_send_photo(chat_id, photo, *args, **kwargs):
        if kwargs.pop("disable_premium_emoji", False) or kwargs.get("caption_entities"):
            return _resilient_send(original_send_photo, chat_id, photo, *args, **kwargs)

        args = list(args)
        caption = args[0] if len(args) > 0 else kwargs.get("caption")
        original_parse_mode = args[1] if len(args) > 1 else kwargs.get("parse_mode")

        if caption:
            html_caption = premium_emoji_html(caption, original_parse_mode)
            if len(args) > 0:
                args[0] = html_caption
            else:
                kwargs["caption"] = html_caption

            if len(args) > 1:
                args[1] = "HTML"
            else:
                kwargs["parse_mode"] = "HTML"

        try:
            return _resilient_send(original_send_photo, chat_id, photo, *args, **kwargs)
        except Exception as e:
            if caption and ("parse" in str(e).lower() or "entity" in str(e).lower() or "bad request" in str(e).lower()):
                logger.warning(f"Premium emoji HTML failed for send_photo caption; falling back to plain text: {e}")
                fallback_caption = _plain_text_from_html(html_caption)
                if len(args) > 0:
                    args[0] = fallback_caption
                else:
                    kwargs["caption"] = fallback_caption
                if len(args) > 1:
                    args[1] = None
                else:
                    kwargs.pop("parse_mode", None)
                return _resilient_send(original_send_photo, chat_id, photo, *args, **kwargs)
            raise

    def patched_send_document(chat_id, document, *args, **kwargs):
        if kwargs.pop("disable_premium_emoji", False) or kwargs.get("caption_entities"):
            return _resilient_send(original_send_document, chat_id, document, *args, **kwargs)

        args = list(args)
        caption = kwargs.get("caption")
        caption_pos = None
        if caption is None:
            if len(args) > 1:
                caption = args[1]
                caption_pos = 1
            elif len(args) == 1 and not isinstance(args[0], int):
                caption = args[0]
                caption_pos = 0

        original_parse_mode = kwargs.get("parse_mode")
        parse_mode_pos = None
        if original_parse_mode is None:
            if caption_pos == 1 and len(args) > 3:
                original_parse_mode = args[3]
                parse_mode_pos = 3
            elif caption_pos == 0 and len(args) > 1:
                original_parse_mode = args[1]
                parse_mode_pos = 1

        if caption:
            html_caption = premium_emoji_html(caption, original_parse_mode)
            if caption_pos is not None:
                args[caption_pos] = html_caption
            else:
                kwargs["caption"] = html_caption

            if parse_mode_pos is not None:
                args[parse_mode_pos] = "HTML"
            else:
                kwargs["parse_mode"] = "HTML"

        try:
            return _resilient_send(original_send_document, chat_id, document, *args, **kwargs)
        except Exception as e:
            if caption and ("parse" in str(e).lower() or "entity" in str(e).lower() or "bad request" in str(e).lower()):
                logger.warning(f"Premium emoji HTML failed for send_document caption; falling back to plain text: {e}")
                fallback_caption = _plain_text_from_html(html_caption)
                if caption_pos is not None:
                    args[caption_pos] = fallback_caption
                else:
                    kwargs["caption"] = fallback_caption
                if parse_mode_pos is not None:
                    args[parse_mode_pos] = None
                else:
                    kwargs.pop("parse_mode", None)
                return _resilient_send(original_send_document, chat_id, document, *args, **kwargs)
            raise

    # Inline keyboard premium emoji support is installed separately below.
    # It preserves the InlineKeyboardButton class, so TeleBot can still call
    # InlineKeyboardButton.de_json() while parsing callback updates.

    bot_instance.send_message = patched_send_message
    bot_instance.edit_message_text = patched_edit_message_text
    bot_instance.send_photo = patched_send_photo
    bot_instance.send_document = patched_send_document


def _strip_markup_premium_button_fields(reply_markup):
    """Remove custom button icons/styles and restore Unicode emoji fallback.

    This is used only if Telegram/pyTelegramBotAPI rejects the new Bot API
    button fields. It lets the bot keep working on older Telegram stacks.
    """
    if reply_markup is None:
        return None

    rows = getattr(reply_markup, "keyboard", None) or getattr(reply_markup, "inline_keyboard", None) or []
    for row in rows:
        for button in row:
            original_text = getattr(button, "_premium_original_text", None)
            if original_text:
                try:
                    button.text = original_text
                except Exception:
                    pass
            for attr in ("icon_custom_emoji_id", "style"):
                try:
                    if hasattr(button, attr):
                        delattr(button, attr)
                except Exception:
                    pass
    return reply_markup


def _is_button_premium_rejection(error):
    """Return True when retrying without button premium fields is safe."""
    err = str(error).lower()
    return (
        "icon_custom_emoji_id" in err
        or "inline keyboard" in err
        or "reply markup" in err
        or "can't parse inlinekeyboardbutton" in err
        or "can\'t parse inlinekeyboardbutton" in err
    )


def install_inline_button_premium_emoji_patch():
    """Add premium custom emoji icons to inline buttons without replacing the class."""
    if not USE_PREMIUM_INLINE_BUTTONS:
        logger.info("Premium inline button icons disabled: keeping normal Unicode emoji in buttons.")
        return

    button_cls = getattr(types, "InlineKeyboardButton", None)
    if button_cls is None:
        try:
            from telebot import types as _telebot_types
            button_cls = _telebot_types.InlineKeyboardButton
        except Exception:
            return

    if getattr(button_cls, "_premium_emoji_patch_installed", False):
        return

    original_init = button_cls.__init__
    original_to_dict = getattr(button_cls, "to_dict", None)

    def premium_button_init(self, text, *args, **kwargs):
        explicit_icon_id = kwargs.pop("icon_custom_emoji_id", None)
        explicit_style = kwargs.pop("style", None)

        original_text = text
        auto_icon_id, cleaned_text = _extract_leading_premium_emoji(text)
        icon_id = explicit_icon_id or auto_icon_id

        # If icon_custom_emoji_id is used, Telegram shows the icon before text.
        # Remove the leading Unicode emoji to prevent duplicate icons.
        text_to_send = cleaned_text if icon_id else text

        original_init(self, text_to_send, *args, **kwargs)

        if icon_id:
            self.icon_custom_emoji_id = str(icon_id)
            self._premium_original_text = str(original_text)
        if explicit_style:
            self.style = str(explicit_style)

    def premium_button_to_dict(self):
        if original_to_dict is not None:
            data = original_to_dict(self)
        else:
            # Extremely old/future fallback. Keep only public non-empty fields.
            data = {"text": getattr(self, "text", "")}
            for key, value in getattr(self, "__dict__", {}).items():
                if key.startswith("_") or key == "text" or value is None:
                    continue
                data[key] = value

        icon_id = getattr(self, "icon_custom_emoji_id", None)
        style = getattr(self, "style", None)
        if icon_id:
            data["icon_custom_emoji_id"] = str(icon_id)
        if style:
            data["style"] = str(style)
        return data

    button_cls.__init__ = premium_button_init
    if original_to_dict is not None:
        button_cls.to_dict = premium_button_to_dict
    button_cls._premium_emoji_patch_installed = True


def install_reply_markup_fallback_patch(bot_instance):
    """Retry sends once without button premium fields if Telegram rejects them, and wrap sends in retry backoff."""
    for method_name in ("send_message", "edit_message_text", "send_photo", "send_document"):
        current_method = getattr(bot_instance, method_name)

        def make_wrapper(method, name):
            def wrapper(*args, **kwargs):
                try:
                    return _resilient_send(method, *args, **kwargs)
                except Exception as e:
                    reply_markup = kwargs.get("reply_markup")
                    if USE_PREMIUM_INLINE_BUTTONS and reply_markup is not None and _is_button_premium_rejection(e):
                        logger.warning(f"Telegram rejected premium inline button icons in {name}; retrying with Unicode button emojis: {e}")
                        kwargs["reply_markup"] = _strip_markup_premium_button_fields(reply_markup)
                        return _resilient_send(method, *args, **kwargs)
                    raise
            return wrapper

        setattr(bot_instance, method_name, make_wrapper(current_method, method_name))


_target_bot = globals().get("bot")
if _target_bot is not None:
    install_premium_emoji_patch(_target_bot)
    install_inline_button_premium_emoji_patch()
    install_reply_markup_fallback_patch(_target_bot)