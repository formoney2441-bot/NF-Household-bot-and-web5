# email_bot/api.py
from flask import Blueprint, request, jsonify, Flask
import os
from functools import wraps
import logging
import re
from email_bot import storage, expiry, email_fetcher, extractors
from email_bot.permissions import get_user_permissions, API_ACCESS_PERMISSION
from email_bot.utils import log_user_access

# Runtime context from main app
_runtime = {}

def init_api(runtime_ctx):
    global _runtime
    _runtime = runtime_ctx

api_bp = Blueprint('api', __name__, url_prefix='/api')

def get_user_from_request():
    """Extract API key from X-Api-Key header or Authorization bearer."""
    key = request.headers.get('X-Api-Key')
    if not key:
        auth = request.headers.get('Authorization')
        if auth and auth.startswith('Bearer '):
            key = auth.split(' ', 1)[1]
    # Also check JSON body for 'api_key' (legacy)
    if not key and request.is_json:
        data = request.get_json(silent=True) or {}
        key = data.get('api_key') or data.get('token')
    return key

def _rate_limit_key():
    return request.headers.get('X-Api-Key') or request.remote_addr or 'unknown'

def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        key = get_user_from_request()
        if not key:
            return jsonify({'error': 'Missing API key'}), 401
        auth_info = storage.validate_any_token(key)
        if auth_info is None:
            return jsonify({'error': 'Invalid or inactive API key'}), 401
        if API_ACCESS_PERMISSION not in get_user_permissions_for_auth(auth_info):
            return jsonify({'error': 'API access is not enabled for this account'}), 403
        request.auth_info = auth_info
        return f(*args, **kwargs)
    return decorated

def get_user_permissions_for_auth(auth_info):
    if auth_info['type'] == 'telegram':
        return get_user_permissions(auth_info['id'])
    else:
        permissions = storage.get_web_user_permissions(auth_info['id'])
        user = storage.get_web_user_by_id(auth_info['id'])
        if user and user.get('role') == 'super_admin':
            permissions = list(dict.fromkeys(permissions + [API_ACCESS_PERMISSION]))
        return permissions

def can_user_access_email_for_auth(auth_info, email):
    if auth_info['type'] == 'telegram':
        can_access = _runtime.get('can_user_access_email')
        if can_access:
            return can_access(auth_info['id'], email)
        try:
            from email_bot.messages import can_user_access_email
            return can_user_access_email(auth_info['id'], email)
        except Exception:
            return False
    else:
        web_id = auth_info['id']
        return storage.can_web_user_access_email(web_id, email)

@api_bp.route('/')
def index():
    base_url = os.environ.get('PUBLIC_API_URL', '').rstrip('/')
    return jsonify({
        "status": "ok",
        "message": "Email Bot API is running",
        "endpoints": {
            "/api/health": "GET - Health check",
            "/api/emails": "GET - List user's assigned emails",
            "/api/permissions": "GET - List user's permissions",
            "/api/fetch": "POST - Fetch email content (send JSON with 'email' or 'emails' and 'choice')"
        },
        "auth": "Use X-Api-Key: <your-key> header or Authorization: Bearer <token>"
        ,"base_url": base_url or None
    })

@api_bp.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'})

@api_bp.route('/emails', methods=['GET'])
@require_auth
def get_emails():
    auth_info = request.auth_info
    if auth_info['type'] == 'telegram':
        emails = storage.get_user_assigned_emails_with_expired(auth_info['id'])
        result = []
        for email in emails:
            expiry_date = storage.get_user_email_expiry(auth_info['id'], email)
            active = not expiry.is_expiry_date_expired(expiry_date)
            result.append({'email': email, 'expiry': expiry_date, 'active': active})
    else:
        web_id = auth_info['id']
        email_map = storage.get_web_user_email_assignments(web_id)
        result = []
        for email, expiry_date in email_map.items():
            # Single consistent rule: exp_date < today (IST) => expired.
            active = not expiry.is_expiry_date_expired(expiry_date)
            result.append({'email': email, 'expiry': expiry_date, 'active': active})
    return jsonify({'user_id': auth_info['id'], 'emails': result})

@api_bp.route('/permissions', methods=['GET'])
@require_auth
def get_permissions():
    auth_info = request.auth_info
    perms = get_user_permissions_for_auth(auth_info)
    return jsonify({'user_id': auth_info['id'], 'permissions': perms})

class APIUser:
    def __init__(self, user_id, user_type='telegram'):
        self.id = user_id
        if user_type == 'web':
            self.identity = storage.get_web_user_identity(user_id) or {
                'id': user_id, 'type': 'web', 'username': None,
                'full_name': None, 'telegram_id': None,
            }

@api_bp.route('/fetch', methods=['POST'])
@require_auth
def fetch_emails():
    data = request.get_json(silent=True) or {}
    # Support both single email and list
    email_input = data.get('email') or data.get('emails')
    if not email_input:
        return jsonify({'error': 'Provide "email" (string) or "emails" (list)'}), 400
    if isinstance(email_input, str):
        emails = [email_input]
    elif isinstance(email_input, list):
        emails = email_input
    else:
        return jsonify({'error': '"email" must be a string or "emails" a list'}), 400

    email_pattern = re.compile(r'^[^\s@]+@[^\s@]+\.[^\s@]+$')
    emails = list(dict.fromkeys(
        str(email).strip().lower() for email in emails
        if isinstance(email, str) and email_pattern.fullmatch(str(email).strip())
    ))
    if not emails or len(emails) > 50:
        return jsonify({'error': 'Provide between 1 and 50 valid emails'}), 400

    category_key = data.get('choice') or data.get('category')
    if not category_key:
        return jsonify({'error': 'Missing "choice" (e.g., "household", "2FA", "reset", etc.)'}), 400

    # Map friendly names to internal categories
    cat_map = {
        '2fa': 'Login Code',
        'login_code': 'Login Code',
        'reset': 'Reset',
        'household': 'Household',
        'verify_email': 'Verify Email',
        'verification': 'Verification Code',
        'verification_after_login': 'Verification Code After Login',
        'verification_code_after_login': 'Verification Code After Login',
        'tv_login': 'TV Login',
        'tv': 'TV Login',
    }
    category = cat_map.get(str(category_key).lower())
    if not category:
        return jsonify({'error': f'Invalid choice. Allowed: {list(cat_map.keys())}'}), 400

    auth_info = request.auth_info
    # Check permission for category
    perms = get_user_permissions_for_auth(auth_info)
    if category not in perms:
        return jsonify({'error': f'Not authorized for category "{category}"'}), 403

    # Validate each email access
    invalid_emails = []
    for email in emails:
        if not can_user_access_email_for_auth(auth_info, email):
            invalid_emails.append(email)
    if invalid_emails:
        return jsonify({
            'error': 'Some emails are not assigned or expired',
            'invalid_emails': invalid_emails
        }), 403

    fetch_func = _runtime.get('fetch_emails_concurrently')
    if not fetch_func:
        return jsonify({'error': 'Fetch function not available'}), 500

    results = fetch_func(emails, category)
    response = {}
    log_func = _runtime.get('log_user_access')
    for email, (content, fetch_time) in results.items():
        is_found = content and "Error:" not in content and "No new" not in content and "No relevant" not in content
        code = None
        link = None
        country = None
        if is_found:
            if category == 'Login Code':
                code = extractors.extract_login_code(content)
                if code == "No 4-digit code found.":
                    code = None
            elif category == 'Verification Code':
                code = extractors.extract_verification_code(content)
                if code == "No 6-digit verification code found.":
                    code = None
            elif category == 'Verification Code After Login':
                code = extractors.extract_verification_code_after_login('', content)
            elif category == 'Reset':
                link = extractors.extract_reset_link(content)
                if link == "No reset link found.":
                    link = None
            elif category == 'Household':
                links = extractors.extract_household_links(content)
                if links != "No household links found.":
                    link = links  # may be multiple lines
            elif category == 'Verify Email':
                link = extractors.extract_verify_email_link(content)
                if link == "No verification link found.":
                    link = None
            elif category == 'TV Login':
                link = extractors.extract_tv_login_link(content)
                if link == "No TV login link found.":
                    link = None
            country = extractors.extract_account_region(content)
            if not country and content:
                m_reg = re.search(r'Account Region\s*:\s*([^\n\r]+)', content)
                if m_reg:
                    country = m_reg.group(1).strip()
        response[email] = {
            'found': is_found,
            'content': content if not is_found else None,
            'code': code,
            'link': link,
            'country': country,
            'fetch_time_seconds': fetch_time
        }
        if is_found and log_func:
            try:
                api_user = APIUser(auth_info['id'], auth_info['type'])
                log_func(api_user, f"{category} [API]", email, fetch_time, content)
            except Exception as e:
                logging.error(f"Failed to log API access for {email}: {e}")

    return jsonify({'user_id': auth_info['id'], 'category': category, 'results': response})


def create_standalone_app():
    standalone = Flask(__name__)
    standalone.secret_key = os.environ.get('FLASK_SECRET_KEY') or 'email-bot-standalone-secret'
    standalone.register_blueprint(api_bp)
    return standalone

app = create_standalone_app()