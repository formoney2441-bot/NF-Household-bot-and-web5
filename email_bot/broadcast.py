from email_bot.config import bot, ADMIN_ID, logger
from email_bot.storage import APPROVED_USERS
import time

def broadcast_to_users(broadcast_data, exclude_admin=True):
    """Send broadcast message to all approved users"""
    successful = 0
    failed = 0
    total_users = 0
    
    broadcast_type = broadcast_data.get("type")
    content = broadcast_data.get("content")
    
    for user_id in APPROVED_USERS:
        if exclude_admin and user_id == ADMIN_ID:
            continue
            
        total_users += 1
        try:
            if broadcast_type == "text":
                bot.send_message(user_id, content)
            elif broadcast_type == "photo":
                bot.send_photo(
                    user_id,  
                    content["file_id"],  
                    caption=content.get("caption", "")
                )
            successful += 1
            time.sleep(0.1)
        except Exception as e:
            failed += 1
            logger.error(f"Failed to send broadcast to {user_id}: {str(e)}")
    
    return total_users, successful, failed