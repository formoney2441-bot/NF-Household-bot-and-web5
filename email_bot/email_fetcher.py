from email_bot.config import EMAIL_USER, EMAIL_PASS, logger, IST
from email_bot.utils import clean_urls
from email_bot.extractors import extract_account_region, extract_login_code, extract_verification_code, extract_verification_code_after_login, is_verification_code_after_login, extract_reset_link, extract_household_links, extract_verify_email_link, extract_tv_login_link, FLAG_EMOJIS
import imaplib, email, email.utils, html, time, concurrent.futures, threading
from datetime import datetime, timedelta
import pytz
from email.header import decode_header, make_header

IMAP_SEMAPHORE = threading.BoundedSemaphore(value=3)


def _to_header_addresses(message):
    """Return normalized addresses from the RFC ``To`` header only."""
    raw_to = message.get("To", "")
    if not raw_to:
        return set()

    try:
        decoded_to = str(make_header(decode_header(raw_to)))
    except (TypeError, ValueError):
        decoded_to = str(raw_to)

    return {
        address.strip().lower()
        for _display_name, address in email.utils.getaddresses([decoded_to])
        if address and "@" in address
    }


def _to_header_matches(message, receiver_email):
    """Check the requested mailbox against only the message's ``To`` header."""
    receiver = str(receiver_email).strip().lower()
    return bool(receiver) and receiver in _to_header_addresses(message)


def _email_in_body(message, receiver_email):
    """Return whether the assigned address appears in decoded message text.

    Forwarded and re-wrapped Gmail messages frequently lose the original RFC
    ``To`` header.  The reference bot accepts those messages when the assigned
    address is present in the actual plain-text/HTML body.  Attachments are
    deliberately excluded so an arbitrary attached document cannot authorize a
    message.
    """
    receiver = str(receiver_email).strip().lower()
    if not receiver:
        return False
    try:
        return receiver in _extract_email_body(message).lower()
    except Exception:
        return False


def _extract_email_body(message):
    """Extract text from all parts (plain and HTML, including nested messages).

    Ported from the Web Household 4.0 fetcher: HTML-only login mails must not
    be skipped. HTML is kept raw so link regexes can find href URLs; entities
    are decoded afterwards so things like &amp; do not corrupt values.
    """
    texts = []
    stack = [(message, 0)]
    seen = set()
    max_depth = 20

    while stack:
        part, depth = stack.pop()
        if depth > max_depth:
            continue
        part_id = id(part)
        if part_id in seen:
            continue
        seen.add(part_id)

        if part.is_multipart():
            for sub in part.get_payload():
                stack.append((sub, depth + 1))
            continue

        disposition = (part.get("Content-Disposition") or "").lower()
        if "attachment" in disposition:
            continue

        content_type = (part.get_content_type() or "").lower()
        if content_type not in ("text/plain", "text/html", "message/rfc822"):
            continue

        try:
            payload = part.get_payload(decode=True)
            if not payload:
                continue
            if content_type in ("text/plain", "text/html"):
                charset = part.get_content_charset() or "utf-8"
                texts.append(payload.decode(charset, errors="ignore"))
            elif content_type == "message/rfc822":
                try:
                    inner = email.message_from_bytes(payload)
                    stack.append((inner, depth + 1))
                except Exception:
                    pass
        except Exception:
            continue

    full_body = html.unescape("\n".join(texts))
    return clean_urls(full_body)


FETCH_EXPIRY = {
    "Login Code": timedelta(minutes=15),
    "Household": timedelta(minutes=15),
    "TV Login": timedelta(minutes=15),
    "Verification Code": timedelta(minutes=10),
    "Verification Code After Login": timedelta(minutes=15),
    "Reset": timedelta(hours=24),
    "Verify Email": timedelta(hours=48),
}


def get_fetch_time_threshold(category, now=None):
    """Return the UTC cutoff for a category-specific email fetch."""
    if now is None:
        now = datetime.now(pytz.utc)
    return now - FETCH_EXPIRY.get(category, timedelta(minutes=15))


def fetch_email_for_account(receiver_email, category):
    """Fetch email for a single account with retry logic and connection throttling."""
    max_retries = 3
    base_delay = 2
    for attempt in range(max_retries):
        start_time = time.time()
        imap = None
        acquired_sem = False
        try:
            acquired_sem = IMAP_SEMAPHORE.acquire(timeout=30)
            if not acquired_sem:
                logger.warning(f"Timeout waiting for IMAP semaphore for {receiver_email}")
                continue

            imap = imaplib.IMAP4_SSL("imap.gmail.com", timeout=30)
            imap.login(EMAIL_USER, EMAIL_PASS)
            
            time_threshold = get_fetch_time_threshold(category)
            since_date = time_threshold.strftime("%d-%b-%Y")
            # TEXT is required for forwarded messages whose original recipient
            # is present in the body rather than Gmail's current To header.
            search_criteria = f'(TEXT "{receiver_email}") (SINCE "{since_date}")'

            # Scan inbox first, then Spam/All Mail if no match
            mailboxes_to_check = [
                "inbox",
                '"[Gmail]/Spam"',
                '"[Gmail]/All Mail"',
            ]

            result_content = None
            time_info = ""
            email_found = False

            for mailbox in mailboxes_to_check:
                try:
                    status, _ = imap.select(mailbox, readonly=True)
                except imaplib.IMAP4.error:
                    continue
                if status != 'OK':
                    continue
                status, messages = imap.search(None, search_criteria)
                if status != 'OK' or not messages or not messages[0]:
                    continue

                candidate_ids = messages[0].split()
                for message_id in reversed(candidate_ids[-10:]):
                    status, msg_data = imap.fetch(message_id, "(RFC822)")
                    if not isinstance(msg_data, list):
                        continue
                        
                    for response_part in msg_data:
                        if isinstance(response_part, tuple):
                            msg = email.message_from_bytes(response_part[1])

                            # Gmail's TO search is only a preliminary filter. Validate
                            # the actual RFC To header so From, Delivered-To, mailed-by,
                            # signed-by, and other Gmail metadata cannot select a mail.
                            if not (_to_header_matches(msg, receiver_email) or
                                    _email_in_body(msg, receiver_email)):
                                continue

                            date_ = msg.get("Date")

                            email_date = None
                            try:
                                email_date = email.utils.parsedate_to_datetime(date_)
                                if email_date.tzinfo is None:
                                    email_date = email_date.replace(tzinfo=pytz.utc)
                                if email_date < time_threshold:
                                    continue
                                india_time = email_date.astimezone(IST).strftime('%d/%m, %I:%M %p')
                                time_info = f"🗓 Email Time: {india_time} (India)\n"
                            except Exception:
                                time_info = "🗓 Email Time: Unavailable\n"
                            if email_date is not None and email_date < time_threshold:
                                continue
                            
                            subject = msg.get("Subject", "")
                            try:
                                subject = str(make_header(decode_header(subject)))
                            except (TypeError, ValueError):
                                pass
                            body = _extract_email_body(msg)
                            
                            region_code = extract_account_region(body)
                            region_info = ""
                            if region_code and region_code in FLAG_EMOJIS:
                                emoji, p_id, c_name = FLAG_EMOJIS[region_code]
                                region_info = f"\n🌍Account Region : {c_name}"
                            elif region_code:
                                region_info = f"\n🌍Account Region : {region_code}"

                            if category == "Login Code":
                                code = extract_login_code(body, subject)
                                if code != "No 4-digit code found.":
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n🔢 Login Code: {code}{region_info}")
                                    email_found = True
                            elif category == "Verification Code":
                                if is_verification_code_after_login(subject, body):
                                    continue
                                code = extract_verification_code(body)
                                if code != "No 6-digit verification code found.":
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n🔢 Verification Code: {code}{region_info}\n\n⚠️ Warning: This code may allow the user to change the email or other sensitive account settings. Only share it with a trusted user.")
                                    email_found = True
                            elif category == "Verification Code After Login":
                                code = extract_verification_code_after_login(subject, body)
                                if code:
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n🔢 Verification Code After Login: {code}{region_info}")
                                    email_found = True
                            elif category == "Reset":
                                link = extract_reset_link(body)
                                if link != "No reset link found.":
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n🔑 Reset Link: {link}{region_info}")
                                    email_found = True
                            elif category == "Household":
                                links = extract_household_links(body)
                                if links != "No household links found.":
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n🏠 Household Link(s):\n{links}{region_info}")
                                    email_found = True
                            elif category == "Verify Email":
                                link = extract_verify_email_link(body)
                                if link != "No verification link found.":
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n✅ Verification Link: {link}{region_info}")
                                    email_found = True
                            elif category == "TV Login":
                                link = extract_tv_login_link(body)
                                if link != "No TV login link found.":
                                    result_content = (f"{time_info}📧 Email: {receiver_email}\n📺 TV Login Link: {link}\n\n⚠️ Note: Link expires in 15 minutes{region_info}")
                                    email_found = True
                            
                            if email_found:
                                break
                    if email_found:
                        break
                if email_found:
                    break
            
            end_time = time.time()
            fetch_time = end_time - start_time
            
            if not email_found:
                message = "No relevant email found in the specified time frame"
                if category == "Login Code":
                    message = "No new Sign-in Mail came please check and send code again"
                elif category == "Verification Code":
                    message = "No new Verification Code Mail came in last 10 minutes, please check and send code again"
                elif category == "Verification Code After Login":
                    message = "No new Verification Code After Login Mail came in last 15 minutes, please check and send code again"
                elif category == "Household":
                    message = "No new Household code Mail came please check and send code again"
                elif category == "Reset":
                    message = "No new Reset mail came, Please send it."
                elif category == "Verify Email":
                    message = "No new Verification Email came in the last 48 hours, please check and send again."
                elif category == "TV Login":
                    message = "No new TV Login Link email came in the last 15 minutes, please check and send again."
                return message, fetch_time
            
            return result_content, fetch_time
            
        except (imaplib.IMAP4.error, ConnectionResetError, ConnectionError) as e:
            logger.warning(f"Attempt {attempt + 1}/{max_retries} failed for {receiver_email} with error: {e}")
            if attempt + 1 == max_retries:
                logger.error(f"All retries failed for {receiver_email}. Giving up.")
                end_time = time.time()
                return f"Error: The email server connection failed after {max_retries} attempts. Please try again later.", end_time - start_time
            
            delay = base_delay * (2 ** attempt)
            logger.info(f"Retrying in {delay} seconds...")
            time.sleep(delay)
        except Exception as e:
            end_time = time.time()
            logger.error(f"An unexpected error occurred while fetching email for {receiver_email}: {e}")
            return f"Error: {str(e)}", end_time - start_time
            
        finally:
            if imap:
                try:
                    imap.close()
                except Exception:
                    pass
                try:
                    imap.logout()
                except Exception:
                    pass
            if acquired_sem:
                try:
                    IMAP_SEMAPHORE.release()
                except ValueError:
                    pass

    return "Error: An unknown issue occurred in the email fetching process.", time.time() - start_time

def fetch_emails_concurrently(email_list, category):
    """Process multiple emails concurrently with throttled worker threads"""
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as executor:
        future_to_email = {
            executor.submit(fetch_email_for_account, email, category): email
            for email in email_list
        }
        for future in concurrent.futures.as_completed(future_to_email):
            email = future_to_email[future]
            try:
                results[email] = future.result()
            except Exception as e:
                results[email] = (f"Error: {str(e)}", 0)

    # Reclaim heap and glibc arena allocations after batch fetching
    try:
        from app import trim_memory
        trim_memory()
    except Exception:
        pass
    return results