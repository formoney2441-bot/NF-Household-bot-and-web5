"""Bot startup and polling lifecycle."""
import sys
import signal
import threading
import os
import time
from telebot import types

from email_bot import backup, config, emoji, expiry, storage
from email_bot import admin_handlers, user_handlers


def run_bot(start_flask_api=True):
    logger = config.logger
    bot = config.bot

    if not config.verify_data_directory():
        logger.critical("Shutting down due to unwritable data directory.")
        sys.exit(1)

    storage.init_sqlite_database()

    storage.load_approved_users()
    storage.load_sub_admin_users()
    storage.load_sub_admin_assignments()
    storage.load_user_email_assignments()
    storage.load_renewal_decisions()
    storage.load_admin_expiry_permissions()

    user_handlers.ensure_super_admin_permissions()

    # ---- Install premium emoji patches ----
    emoji.install_premium_emoji_patch(bot)
    emoji.install_inline_button_premium_emoji_patch()
    emoji.install_reply_markup_fallback_patch(bot)
    # ---------------------------------------

    # ---- Clear any previous polling/webhook ----
    try:
        bot.remove_webhook()
        logger.info("Removed existing webhook (if any).")
    except Exception as e:
        logger.warning(f"Could not remove webhook: {e}")

    try:
        bot.stop_polling()
        time.sleep(1)  # give time to release
    except Exception:
        pass
    # --------------------------------------------

    # ---- Set bot commands ----
    default_commands = [
        types.BotCommand("start", "Start the bot"),
        types.BotCommand("renew", "View emails due for renewal tomorrow"),
        types.BotCommand("accounts", "View assigned emails"),
    ]
    if config.ADMIN_ID:
        admin_commands = [
            types.BotCommand("admin", "Open admin panel"),
            types.BotCommand("stats", "Live system and email stats"),
            types.BotCommand("setexpiry", "Set expiry date for a user"),
            types.BotCommand("subadmins", "Manage sub admins"),
            types.BotCommand("gen_token", "Generate API token for a user"),
        ]
        default_commands.extend(admin_commands)

    try:
        bot.set_my_commands(default_commands)
    except Exception as e:
        logger.error(f"Error setting bot commands: {e}")

    # ---- Start background threads ----
    storage.data_health_check()
    backup.start_daily_backup_thread()
    expiry.start_expiry_reminder_thread()

    # ---- Start Flask API ----
    if start_flask_api:
        from email_bot.api import app as flask_app, init_api
        from email_bot import messages
        init_api({
            'get_user_assigned_emails_with_expired': storage.get_user_assigned_emails_with_expired,
            'get_user_email_expiry': storage.get_user_email_expiry,
            'is_user_email_expired': expiry.is_user_email_expired,
            'can_user_access_email': messages.can_user_access_email,
        })
        port = int(os.getenv('PORT', 5000))
        def start_flask():
            flask_app.run(host='0.0.0.0', port=port, debug=False, use_reloader=False)
        web_thread = threading.Thread(target=start_flask, daemon=True)
        web_thread.start()
        logger.info(f"Flask API started on port {port}")
    else:
        logger.info("Flask API startup skipped because the web app is already hosting the interface.")

    # ---- Graceful shutdown ----
    def _shutdown_handler(signum, frame):
        logger.info(f"Received signal {signum}, shutting down gracefully...")
        try:
            bot.stop_polling()
        except Exception:
            pass
        sys.exit(0)

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, _shutdown_handler)
        signal.signal(signal.SIGTERM, _shutdown_handler)

    # ============================================================
    #           ROBUST POLLING WITH AUTOMATIC RECONNECTION
    # ============================================================
    logger.info("Bot startup sequence complete. Starting polling...")

    while True:
        try:
            logger.info("Polling started.")
            bot.polling(
                timeout=60,
                long_polling_timeout=60,
                skip_pending=False
            )
            logger.warning("Polling stopped unexpectedly. Restarting in 5 seconds...")
            time.sleep(5)
        except KeyboardInterrupt:
            logger.info("Polling stopped by user. Exiting.")
            break
        except Exception as e:
            logger.error(f"Polling error: {e}", exc_info=True)
            logger.info("Restarting polling in 5 seconds...")
            time.sleep(5)
            continue


if __name__ == "__main__":
    run_bot()