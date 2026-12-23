import os
import sys

# Configure Linux glibc memory arenas & process defaults to reduce RAM on Railway
os.environ.setdefault("MALLOC_ARENA_MAX", "2")
os.environ.setdefault("PYTHONUNBUFFERED", "1")
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import sqlite3
import hashlib
import secrets
import re
import threading
import json
import time
import gc
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_from_directory
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash

def trim_memory():
    """Explicitly collect Python cyclic garbage and return freed heap pages to the OS kernel on Linux."""
    gc.collect()
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        libc.malloc_trim(0)
    except Exception:
        pass

# Import bot modules
from email_bot import storage, expiry, permissions, email_fetcher, utils, extractors
from email_bot.config import DATA_DIR, logger, IST, DATE_FORMAT, ADMIN_ID, SQLITE_DB_PATH
from email_bot.api import api_bp, init_api
from email_bot.main import run_bot as run_telegram_bot
from email_bot.utils import log_user_access, notify_main_admin

# ---------------------- Flask Setup ----------------------
app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
if not os.environ.get('FLASK_SECRET_KEY'):
    logger.warning('FLASK_SECRET_KEY is not configured; sessions will reset on restart.')
secure_cookie = os.environ.get('SESSION_COOKIE_SECURE', '').strip().lower() in {'1', 'true', 'yes', 'on'}
app.config['SESSION_COOKIE_SECURE'] = secure_cookie
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_PERMANENT'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
ALLOW_PUBLIC_REGISTRATION = os.environ.get('ALLOW_PUBLIC_REGISTRATION', 'true').strip().lower() in {'1', 'true', 'yes', 'on'}

# ---------------------- Register API Blueprint ----------------------
runtime_ctx = {
    'get_user_assigned_emails_with_expired': storage.get_user_assigned_emails_with_expired,
    'get_user_email_expiry': storage.get_user_email_expiry,
    'is_user_email_expired': expiry.is_user_email_expired,
    'get_user_permissions': permissions.get_user_permissions,
    'can_user_access_email': permissions.can_user_access_email,
    'fetch_emails_concurrently': email_fetcher.fetch_emails_concurrently,
    'validate_api_token': storage.validate_any_token,
    'log_user_access': log_user_access,
    'get_web_user_permissions': storage.get_web_user_permissions,
    'user_email_assignments': storage.USER_EMAIL_ASSIGNMENTS,
}
init_api(runtime_ctx)
app.register_blueprint(api_bp)

# ---------------------- Web Users DB ----------------------
WEB_DB_PATH = SQLITE_DB_PATH

def normalize_telegram_id(value):
    if value is None or str(value).strip() == '':
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None

def get_db_connection():
    conn = sqlite3.connect(WEB_DB_PATH, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA busy_timeout = 30000;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA cache_size = -1000;")
        conn.execute("PRAGMA wal_autocheckpoint = 100;")
    except Exception:
        pass
    return conn

class LoginRateLimiter:
    """Thread-safe in-memory login rate limiter with lockout cooldown."""
    def __init__(self, max_attempts=5, window_seconds=600, lockout_seconds=900):
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.lockout_seconds = lockout_seconds
        self._lock = threading.Lock()
        self._attempts = {}  # key -> list of float timestamps
        self._lockouts = {}  # key -> float timestamp of lockout expiration

    def check_lockout(self, key):
        """Returns (is_locked, remaining_seconds)."""
        now = time.time()
        with self._lock:
            expiry = self._lockouts.get(key)
            if expiry:
                if now < expiry:
                    return True, int(expiry - now)
                else:
                    self._lockouts.pop(key, None)
                    self._attempts.pop(key, None)
            return False, 0

    def record_failure(self, key):
        """Records a failed attempt; triggers lockout if threshold reached. Returns (is_locked, remaining_seconds)."""
        now = time.time()
        with self._lock:
            cutoff = now - self.window_seconds
            timestamps = [t for t in self._attempts.get(key, []) if t > cutoff]
            timestamps.append(now)
            self._attempts[key] = timestamps
            if len(timestamps) >= self.max_attempts:
                lockout_until = now + self.lockout_seconds
                self._lockouts[key] = lockout_until
                self._attempts.pop(key, None)
                return True, int(self.lockout_seconds)
            return False, 0

    def record_success(self, key):
        """Clears failed attempts and lockouts on successful login."""
        with self._lock:
            self._attempts.pop(key, None)
            self._lockouts.pop(key, None)

login_limiter = LoginRateLimiter(max_attempts=5, window_seconds=600, lockout_seconds=900)

def init_web_db():
    storage.init_sqlite_database()
    conn = get_db_connection()
    c = conn.cursor()
    # Check existing columns
    c.execute("PRAGMA table_info(web_users)")
    columns = [col[1] for col in c.fetchall()]
    if 'approved' not in columns:
        c.execute("ALTER TABLE web_users ADD COLUMN approved INTEGER DEFAULT 0")
    if 'api_token' not in columns:
        c.execute("ALTER TABLE web_users ADD COLUMN api_token TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_web_users_api_token ON web_users(api_token)")
    if 'permissions' not in columns:
        c.execute("ALTER TABLE web_users ADD COLUMN permissions TEXT")

    # Ensure super admin exists/updated from environment
    default_username = os.environ.get('WEB_ADMIN_USERNAME', 'admin')
    default_password = os.environ.get('WEB_ADMIN_PASSWORD')
    default_telegram_id = normalize_telegram_id(os.environ.get('WEB_ADMIN_TELEGRAM_ID'))
    if default_telegram_id is None and ADMIN_ID:
        default_telegram_id = normalize_telegram_id(ADMIN_ID)

    super_admin_id = None
    c.execute('SELECT id FROM web_users WHERE role = "super_admin"')
    row = c.fetchone()
    if row:
        super_admin_id = row[0]
    elif default_telegram_id is not None:
        c.execute('SELECT id FROM web_users WHERE telegram_id = ?', (default_telegram_id,))
        row = c.fetchone()
        if row:
            super_admin_id = row[0]
    
    if super_admin_id is None:
        c.execute('SELECT id FROM web_users WHERE lower(username) = lower(?)', (default_username,))
        row = c.fetchone()
        if row:
            super_admin_id = row[0]

    # Resolve any potential UNIQUE constraint conflicts on telegram_id or username
    if default_telegram_id is not None:
        c.execute('SELECT id, username FROM web_users WHERE telegram_id = ? AND id != ?',
                  (default_telegram_id, super_admin_id if super_admin_id else -1))
        conflicts = c.fetchall()
        for cid, cusername in conflicts:
            if cusername.startswith('tg_') and super_admin_id:
                c.execute('UPDATE OR IGNORE web_email_assignments SET web_user_id = ? WHERE web_user_id = ?', (super_admin_id, cid))
                c.execute('DELETE FROM web_email_assignments WHERE web_user_id = ?', (cid,))
                c.execute('DELETE FROM web_users WHERE id = ?', (cid,))
            else:
                c.execute('UPDATE web_users SET telegram_id = NULL WHERE id = ?', (cid,))

    c.execute('SELECT id FROM web_users WHERE lower(username) = lower(?) AND id != ?',
              (default_username, super_admin_id if super_admin_id else -1))
    conflicts_u = c.fetchall()
    for cid, in conflicts_u:
        alt_uname = f"{default_username}_{cid}"
        c.execute('UPDATE web_users SET username = ? WHERE id = ?', (alt_uname, cid))

    if super_admin_id:
        if default_password:
            pwd_hash = generate_password_hash(default_password)
            c.execute('''
                UPDATE web_users 
                SET username = ?, password_hash = ?, full_name = ?, telegram_id = ?, role = "super_admin", approved = 1
                WHERE id = ?
            ''', (default_username, pwd_hash, 'Super Admin', default_telegram_id, super_admin_id))
            logger.info("Updated super admin credentials from environment.")
        else:
            c.execute('''
                UPDATE web_users 
                SET username = ?, full_name = ?, telegram_id = ?, role = "super_admin", approved = 1
                WHERE id = ?
            ''', (default_username, 'Super Admin', default_telegram_id, super_admin_id))
            logger.info("Updated super admin record from environment.")
    else:
        if not default_password:
            default_password = secrets.token_urlsafe(24)
            logger.warning(
                "WEB_ADMIN_PASSWORD is not set. A temporary administrator password was generated: %s",
                default_password,
            )
        pwd_hash = generate_password_hash(default_password)
        c.execute('''
            INSERT INTO web_users (username, password_hash, full_name, telegram_id, role, approved)
            VALUES (?, ?, ?, ?, 'super_admin', 1)
        ''', (default_username, pwd_hash, 'Super Admin', default_telegram_id))
        logger.info(f"Created super admin user '{default_username}' with password from environment.")
    conn.commit()
    conn.close()

init_web_db()

storage.load_approved_users()
storage.load_sub_admin_users()
storage.load_sub_admin_assignments()
storage.load_user_email_assignments()
storage.load_web_user_email_assignments()
storage.load_renewal_decisions()
storage.load_admin_expiry_permissions()

def sync_telegram_users_to_web():
    """Keep linked Web records synchronized with Telegram compatibility data."""
    try:
        with get_db_connection() as conn:
            rows = conn.execute('SELECT telegram_id, active FROM users WHERE telegram_id IS NOT NULL').fetchall()
            for telegram_id, active in rows:
                telegram_id = normalize_telegram_id(telegram_id)
                if telegram_id is not None:
                    conn.execute(
                        'UPDATE web_users SET approved = ? WHERE telegram_id = ?',
                        (1 if active else 0, telegram_id),
                    )
                    # Telegram permissions remain authoritative for linked
                    # accounts. Backfill the Web JSON column so the Web UI,
                    # Web API, and older compatibility paths see the same set.
                    telegram_data = storage.APPROVED_USERS.get(telegram_id)
                    if isinstance(telegram_data, dict):
                        conn.execute(
                            'UPDATE web_users SET permissions = ? WHERE telegram_id = ?',
                            (json.dumps(list(dict.fromkeys(telegram_data.get('permissions', [])))), telegram_id),
                        )
                    conn.execute(
                        "UPDATE unified_accounts SET approved = ?, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id IN (SELECT account_id FROM account_identities "
                        "WHERE identity_type = 'telegram' AND identity_id = ?)",
                        (1 if active else 0, str(telegram_id)),
                    )
    except sqlite3.Error as exc:
        logger.error('Could not synchronize Telegram approvals to web users: %s', exc)

sync_telegram_users_to_web()

def _effective_web_permissions(web_user_id, web_row=None):
    """Return the permission source of truth for a Web account.

    Linked accounts historically store permissions in the Telegram tables,
    while newer Web accounts store them in ``web_users.permissions``. Use the
    Telegram set whenever a linked Telegram user exists, and use Web JSON for
    Web-only accounts.
    """
    if web_row is None:
        web_row = get_web_user_by_id(web_user_id)
    if not web_row:
        return []
    telegram_id = normalize_telegram_id(web_row.get('telegram_id'))
    if telegram_id is not None and storage.get_telegram_user(telegram_id) is not None:
        return list(dict.fromkeys(permissions.get_user_permissions(telegram_id)))
    return list(dict.fromkeys(web_row.get('permissions', [])))

def get_user_display_identity(telegram_id):
    telegram_id = normalize_telegram_id(telegram_id)
    with get_db_connection() as conn:
        row = conn.execute(
            'SELECT username, full_name FROM web_users WHERE telegram_id = ?',
            (telegram_id,)
        ).fetchone()
    approved = storage.APPROVED_USERS.get(telegram_id, {})
    bot_name = approved.get('name') if isinstance(approved, dict) else None
    return {
        'username': row[0] if row else f'user_{telegram_id}',
        'full_name': (row[1] if row and row[1] else None) or bot_name or f'User {telegram_id}',
    }

def _format_created_at(raw_dt):
    if not raw_dt:
        return 'N/A'
    s = str(raw_dt).strip().replace('T', ' ')
    if '.' in s:
        s = s.split('.')[0]
    parts = s.split(':')
    if len(parts) >= 2:
        return f"{parts[0]}:{parts[1]}"
    return s

def _web_user_from_row(row):
    if not row:
        return None
    try:
        permissions_value = json.loads(row[8]) if len(row) > 8 and row[8] else []
        permissions_value = permissions_value if isinstance(permissions_value, list) else []
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.warning('Ignoring malformed permissions JSON for web user %s', row[0])
        permissions_value = []
    created_at_val = row[9] if len(row) > 9 else None
    return {
        'id': row[0],
        'web_id': storage.format_web_user_id(row[0]),
        'username': row[1],
        'password_hash': row[2],
        'full_name': row[3],
        'telegram_id': normalize_telegram_id(row[4]),
        'role': row[5],
        'approved': bool(row[6]),
        'api_token': row[7] if len(row) > 7 else None,
        'permissions': permissions_value,
        'created_at': created_at_val
    }

def _check_user_password(user, password):
    if not user or not isinstance(password, str):
        return False
    stored = user.get('password_hash') or ''
    try:
        valid = check_password_hash(stored, password)
    except (ValueError, TypeError):
        valid = secrets.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)
    if valid and not stored.startswith(('scrypt:', 'pbkdf2:')):
        with get_db_connection() as conn:
            conn.execute('UPDATE web_users SET password_hash = ? WHERE id = ?',
                         (generate_password_hash(password), user['id']))
    return valid

def get_web_user(username):
    username = username.strip() if isinstance(username, str) else ''
    conn = get_db_connection()
    c = conn.cursor()
    c.execute('SELECT id, username, password_hash, full_name, telegram_id, role, approved, api_token, permissions, created_at FROM web_users WHERE lower(username) = lower(?)', (username,))
    row = c.fetchone()
    conn.close()
    return _web_user_from_row(row)

def get_web_user_by_id(user_id):
    conn = get_db_connection()
    c = conn.cursor()
    c.execute('SELECT id, username, password_hash, full_name, telegram_id, role, approved, api_token, permissions, created_at FROM web_users WHERE id = ?', (user_id,))
    row = c.fetchone()
    conn.close()
    return _web_user_from_row(row)

WEB_PERMISSION_KEYS = ['Household', 'Reset', 'Login Code', 'Verification Code', 'Verification Code After Login', 'Verify Email', 'TV Login', 'API Access']

def get_current_telegram_id():
    user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    return normalize_telegram_id(user.get('telegram_id')) if user else None

def get_current_admin_permissions():
    user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    if not user:
        return []
    if user['role'] == 'super_admin':
        return WEB_PERMISSION_KEYS[:]
    return [p for p in _effective_web_permissions(user['id'], user) if p in WEB_PERMISSION_KEYS]


def _web_user_approved_by(web_id, approver_id):
    """Return whether the web account's current approval was made by approver_id."""
    try:
        with get_db_connection() as conn:
            row = conn.execute(
                """SELECT l.actor_type, l.actor_id
                   FROM account_audit_log l
                   JOIN account_identities i ON i.account_id = l.account_id
                   WHERE i.identity_type = 'web' AND i.identity_id = ?
                     AND l.action = 'approve_account'
                   ORDER BY l.id DESC LIMIT 1""",
                (str(web_id),),
            ).fetchone()
        return bool(row and row[0] == 'web' and str(row[1]) == str(approver_id))
    except sqlite3.Error:
        return False


def _manageable_scope():
    """Return (Telegram IDs, web IDs) visible/manageable by the current admin."""
    current_user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    if not current_user:
        return set(), set()
    if current_user['role'] == 'super_admin':
        return set(storage.list_telegram_user_ids()) | set(storage.APPROVED_USERS.keys()), {
            u['id'] for u in _get_dashboard_web_users()
        }

    tg_id = get_current_telegram_id()
    telegram_ids = set(permissions.get_manageable_users(tg_id, include_self=True) if tg_id else [])
    web_ids = {current_user['id']}
    with get_db_connection() as conn:
        rows = conn.execute('SELECT id, telegram_id, approved FROM web_users').fetchall()
    for web_id, linked_tg, approved in rows:
        if not approved:
            continue
        if linked_tg is not None and normalize_telegram_id(linked_tg) in telegram_ids:
            web_ids.add(web_id)
        elif _web_user_approved_by(web_id, current_user['id']):
            web_ids.add(web_id)
    return telegram_ids, web_ids


def _admin_can_use_email(email):
    """Email authorization for management actions; expired mail remains manageable."""
    current_user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    if current_user and current_user['role'] == 'super_admin':
        return True
    tg_id = get_current_telegram_id()
    if not tg_id:
        return False
    email = str(email).strip().lower()
    telegram_assignments = storage.get_all_telegram_user_email_assignments()
    return email in telegram_assignments.get(tg_id, {})


def _authorized_email_list(emails):
    return [email for email in emails if _admin_can_use_email(email)]


def _combined_account_email_assignments(telegram_id=None, web_id=None):
    """Return unique assignments for a linked Telegram/Web account.

    Existing databases may contain the same assignment in both tables because
    the Web table is a compatibility projection of the Telegram table.
    Prefer the Telegram value when both identities contain an email, while
    still showing Web-only and Telegram-only rows.
    """
    combined = {}
    if telegram_id is not None:
        telegram_assignments = storage.get_all_telegram_user_email_assignments()
        for email, expiry_date in (telegram_assignments.get(int(telegram_id), {}) or {}).items():
            combined[str(email).strip().lower()] = expiry_date
    if web_id is not None:
        for email, expiry_date in storage.get_web_user_email_assignments(web_id).items():
            combined.setdefault(str(email).strip().lower(), expiry_date)
    return combined


def _email_action_allowed(user_id, email):
    """Check both target-user scope and mailbox ownership for a management action."""
    telegram_ids, web_ids = _manageable_scope()
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        return web_id in web_ids and _admin_can_use_email(email)
    try:
        return int(user_id) in telegram_ids and _admin_can_use_email(email)
    except (TypeError, ValueError):
        return False

def create_web_user(username, password, full_name, role='user', telegram_id=None, approved=0):
    pwd_hash = generate_password_hash(password)
    telegram_id = normalize_telegram_id(telegram_id)
    conn = get_db_connection()
    c = conn.cursor()
    try:
        c.execute('INSERT INTO web_users (username, password_hash, full_name, telegram_id, role, approved) VALUES (?, ?, ?, ?, ?, ?)',
                  (username, pwd_hash, full_name, telegram_id, role, int(approved)))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()

def is_strong_password(password):
    if not isinstance(password, str):
        return False
    if len(password) < 8:
        return False
    if not re.search(r'[A-Z]', password):
        return False
    if not re.search(r'[a-z]', password):
        return False
    if not re.search(r'\d', password):
        return False
    if not re.search(r'[!@#$%^&*()_+\-=\[\]{};:"\\|,.<>/?]', password):
        return False
    return True

# ---------------------- Auth Decorators ----------------------
def _get_csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token

@app.context_processor
def inject_csrf_token():
    return {'csrf_token': _get_csrf_token()}

@app.before_request
def protect_browser_state_changes():
    if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'} and (not request.path.startswith('/api/') or request.path == '/api/search'):
        supplied = request.form.get('_csrf_token') or request.headers.get('X-CSRF-Token')
        if not supplied or not secrets.compare_digest(supplied, session.get('_csrf_token', '')):
            return jsonify({'ok': False, 'error': 'Invalid or missing CSRF token.'}), 400

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'error': 'Please log in again.'}), 401
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        current_user = get_web_user_by_id(session['user_id'])
        if not current_user or not current_user.get('approved'):
            session.clear()
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'error': 'Your account is no longer approved.'}), 401
            flash('Your account is no longer approved.', 'danger')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        user = get_web_user_by_id(session['user_id'])
        if not user or not user['approved'] or user['role'] not in ('admin', 'super_admin'):
            session.clear()
            flash('Admin access required.', 'danger')
            return redirect(url_for('my_emails_page'))
        return f(*args, **kwargs)
    return decorated

# ---------------------- Context Processor ----------------------
@app.context_processor
def inject_globals():
    user = None
    if 'user_id' in session:
        user = get_web_user_by_id(session['user_id'])
    # API base URL from environment or fallback to request host
    api_base_url = os.environ.get('PUBLIC_API_URL', request.host_url.rstrip('/'))
    return {
        'app_name': 'Netflix Access Bot',
        'current_user': user,
        'is_admin_user': user and user['role'] in ('admin', 'super_admin'),
        'is_super_admin_user': user and user['role'] == 'super_admin',
        'today': datetime.now(IST).strftime(DATE_FORMAT),
        'request': request,
        'api_base_url': api_base_url,
    }

@app.route('/api-guide')
@login_required
def api_guide():
    return render_template('api_guide.html')

# ---------------------- Web Routes ----------------------
@app.route('/favicon.ico')
def favicon():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'favicon.ico', mimetype='image/vnd.microsoft.icon')

@app.route('/apple-touch-icon.png')
@app.route('/apple-touch-icon-precomposed.png')
def apple_touch_icon():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'apple-touch-icon.png', mimetype='image/png')

@app.route('/')
def splash():
    return redirect(url_for('login'))

@app.route('/home')
def home():
    return render_template('home.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        client_ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()
        raw_username = request.form.get('username') or ''
        user_key = f"user:{raw_username.strip().lower()}"
        ip_key = f"ip:{client_ip}"

        # Check active lockout
        locked_ip, rem_ip = login_limiter.check_lockout(ip_key)
        locked_user, rem_user = login_limiter.check_lockout(user_key)
        if locked_ip or locked_user:
            rem = max(rem_ip, rem_user)
            mins = max(1, (rem + 59) // 60)
            flash(f"Too many failed login attempts. Please wait {mins} minute(s) before trying again.", 'danger')
            return render_template('login.html'), 429

        username = request.form.get('username')
        password = request.form.get('password')
        remember = request.form.get('remember') == 'on'
        user = get_web_user(username)
        valid_password = False
        if user and isinstance(password, str):
            valid_password = _check_user_password(user, password)
        if user and valid_password:
            login_limiter.record_success(ip_key)
            login_limiter.record_success(user_key)
            if user['role'] == 'super_admin':
                user['approved'] = True
            if not user['approved']:
                flash(f"Your account is pending admin approval. Web ID: {user['web_id']}. Give this ID or your username to a sub-admin or super-admin for approval.", 'warning')
                return render_template('login.html')
            session.clear()
            session['user_id'] = user['id']
            session['telegram_id'] = user.get('telegram_id')
            session.permanent = remember
            flash('Logged in successfully.', 'success')
            logger.info(f"User '{username}' logged in successfully.")
            if user['role'] in ('admin', 'super_admin'):
                return redirect(url_for('dashboard'))
            else:
                return redirect(url_for('my_emails_page'))

        # Authentication failed
        locked1, rem1 = login_limiter.record_failure(ip_key)
        locked2, rem2 = login_limiter.record_failure(user_key)
        if locked1 or locked2:
            rem = max(rem1, rem2)
            mins = max(1, (rem + 59) // 60)
            flash(f"Too many failed login attempts. Account temporarily locked for {mins} minute(s).", 'danger')
            return render_template('login.html'), 429

        flash('Invalid credentials.', 'danger')
        logger.warning(f"Failed login attempt for username '{username}' from IP {client_ip}")
    return render_template('login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    if not ALLOW_PUBLIC_REGISTRATION:
        flash('Public registration is currently closed. Please contact the administrator.', 'warning')
        return redirect(url_for('login'))
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        confirm = request.form.get('confirm_password')
        full_name = request.form.get('full_name')
        telegram_id = normalize_telegram_id(request.form.get('telegram_id'))
        if password != confirm:
            flash('Passwords do not match.', 'danger')
            return render_template('register.html')
        if not is_strong_password(password):
            flash('Password must be at least 8 characters, include uppercase, lowercase, digit, and special character.', 'danger')
            return render_template('register.html')

        # Check if telegram_id is already approved on Telegram
        tg_is_approved = False
        if telegram_id:
            tg_is_approved = (telegram_id == ADMIN_ID) or (telegram_id in storage.APPROVED_USERS)
            if not tg_is_approved:
                try:
                    with storage._sqlite_connect() as conn:
                        row = conn.execute("SELECT active FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
                        if row and row[0]:
                            tg_is_approved = True
                except Exception:
                    pass

        initial_approved = 1 if tg_is_approved else 0
        if create_web_user(username, password, full_name, role='user', telegram_id=telegram_id, approved=initial_approved):
            created_user = get_web_user(username)
            if created_user and telegram_id:
                storage.sync_web_telegram_link(created_user['id'], telegram_id)

            if initial_approved:
                flash('Account created and automatically approved via your linked Telegram account! You can now log in.', 'success')
            else:
                web_id = created_user['web_id'] if created_user else 'unavailable'
                flash(f'Account created! Your Web ID is {web_id}. Please provide this ID or your username to a sub-admin or super-admin for approval.', 'success')
            return redirect(url_for('login'))
        flash('Username already exists.', 'danger')
    return render_template('register.html')

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    user = get_web_user_by_id(session['user_id'])
    if request.method == 'POST':
        if request.form.get('action') == 'link_telegram':
            telegram_id = normalize_telegram_id(request.form.get('telegram_id'))
            link_password = request.form.get('link_password', '')
            if not telegram_id:
                flash('Enter a valid numeric Telegram ID.', 'danger')
                return render_template('profile.html', user=user)
            if not _check_user_password(user, link_password):
                flash('Password is incorrect.', 'danger')
                return render_template('profile.html', user=user)
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('SELECT id FROM web_users WHERE telegram_id = ? AND id != ?', (telegram_id, user['id']))
            if c.fetchone():
                conn.close()
                flash('That Telegram ID is already linked to another web account.', 'danger')
                return render_template('profile.html', user=user)
            c.execute('UPDATE web_users SET telegram_id = ? WHERE id = ?', (telegram_id, user['id']))
            conn.commit()
            conn.close()

            session['telegram_id'] = telegram_id
            # Synchronize approval, permissions, and email access bidirectionally
            storage.sync_web_telegram_link(user['id'], telegram_id)
            flash('Telegram account linked successfully! All permissions and email access are now synchronized.', 'success')
            return redirect(url_for('profile'))
        # Change password
        current = request.form.get('current_password')
        new_pwd = request.form.get('new_password')
        confirm = request.form.get('confirm_password')
        if not _check_user_password(user, current):
            flash('Current password is incorrect.', 'danger')
            return render_template('profile.html', user=user)
        if new_pwd != confirm:
            flash('New passwords do not match.', 'danger')
            return render_template('profile.html', user=user)
        if not is_strong_password(new_pwd):
            flash('Password must be at least 8 characters, include uppercase, lowercase, digit, and special character.', 'danger')
            return render_template('profile.html', user=user)
        new_hash = generate_password_hash(new_pwd)
        conn = get_db_connection()
        c = conn.cursor()
        c.execute('UPDATE web_users SET password_hash = ? WHERE id = ?', (new_hash, user['id']))
        conn.commit()
        conn.close()
        flash('Password updated successfully.', 'success')
        return redirect(url_for('profile'))
    api_keys = storage.list_api_keys(user['id'], 'web')
    return render_template('profile.html', user=user, api_keys=api_keys)


@app.route('/profile/create-api-key', methods=['POST'])
@login_required
def create_api_key():
    user = get_web_user_by_id(session['user_id'])
    if not user or (user['role'] != 'super_admin' and 'API Access' not in user.get('permissions', [])):
        flash('API Access permission is required to create an API key.', 'danger')
        return redirect(url_for('profile'))
    name = (request.form.get('key_name') or '').strip()
    if not name:
        flash('Please enter a name for the API key.', 'danger')
        return redirect(url_for('profile'))
    try:
        key = storage.create_api_key(user['id'], 'web', name)
    except Exception as e:
        logger.exception('Failed to create API key')
        key = None
    if key:
        flash(f'API key created: {key}', 'success')
    else:
        flash('Failed to create API key.', 'danger')
    return redirect(url_for('profile'))


@app.route('/profile/delete-api-key/<int:key_id>', methods=['POST'])
@login_required
def delete_api_key(key_id):
    user = get_web_user_by_id(session['user_id'])
    try:
        ok = storage.revoke_api_key(key_id, user['id'], 'web')
    except Exception:
        logger.exception('Failed to revoke API key')
        ok = False
    if ok:
        flash('API key revoked.', 'success')
    else:
        flash('API key not found or not yours.', 'danger')
    return redirect(url_for('profile'))

@app.route('/logout', methods=['POST'])
@login_required
def logout():
    session.clear()
    flash('Logged out.', 'info')
    return redirect(url_for('login'))

# ---------------------- Dashboard (Admin only) ----------------------
def _get_dashboard_web_users():
    """Return all web users as a list of dicts (id, username, full_name, role, approved, telegram_id)."""
    conn = get_db_connection()
    c = conn.cursor()
    c.execute('SELECT id, username, full_name, role, approved, telegram_id FROM web_users')
    rows = c.fetchall()
    conn.close()
    return [
        {
            'id': r[0], 'username': r[1], 'full_name': r[2],
            'web_id': storage.format_web_user_id(r[0]),
            'role': r[3], 'approved': bool(r[4]), 'telegram_id': r[5],
        }
        for r in rows
    ]


def _get_dashboard_searches_and_events():
    today_prefix = datetime.now(IST).strftime('%Y-%m-%d')
    searches_today = 0
    recent_searches = []
    recent_events = []
    try:
        with get_db_connection() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT COUNT(*) FROM access_logs WHERE created_at LIKE ?", (f"{today_prefix}%",)).fetchone()
            if row:
                searches_today = row[0]

            rows = conn.execute(
                "SELECT id, user_id, category, email, fetch_time, message, created_at, user_type, username, full_name, telegram_id "
                "FROM access_logs ORDER BY id DESC LIMIT 10"
            ).fetchall()
            for r in rows:
                item = dict(r)
                display_name = item.get('full_name') or item.get('username') or f"User {item.get('user_id')}"
                item['display_name'] = display_name
                item['status'] = 'success'
                recent_searches.append(item)
                recent_events.append({
                    'created_at': item.get('created_at', ''),
                    'message': f"{display_name} ({item.get('user_type') or 'user'}) accessed {item.get('category', 'inbox')} for {item.get('email', '')}",
                    'event_type': item.get('category', 'access'),
                })
    except Exception as e:
        logger.warning(f"Error fetching access logs for dashboard: {e}")
    return searches_today, recent_events, recent_searches


def _calculate_dashboard_stats(current_user):
    if current_user['role'] == 'super_admin':
        manageable_telegram_users = list(storage.APPROVED_USERS.keys())
    else:
        tg_id = get_current_telegram_id()
        manageable_telegram_users = permissions.get_manageable_users(tg_id, include_self=True) if tg_id else []

    tg_users = manageable_telegram_users
    web_users = _get_dashboard_web_users()
    if current_user['role'] != 'super_admin':
        # Sub-admins must not see pending accounts or any users outside their
        # Telegram assignment scope on the dashboard. Their own web account
        # remains visible even when Telegram linking is optional.
        web_users = [
            user for user in web_users
            if user['approved'] and (
                user['id'] == current_user['id']
                or user['telegram_id'] in manageable_telegram_users
                or user['id'] in _manageable_scope()[1]
            )
        ]

    # --- Users -------------------------------------------------------------
    # Count canonical accounts rather than adding Telegram and Web identities
    # independently. A Telegram user with a linked Web account is one user in
    # the Users directory and must not be counted twice on the dashboard.
    unified_users = storage.list_unified_accounts(include_pending=False)
    if current_user['role'] != 'super_admin':
        manageable_tg_ids, manageable_web_ids = _manageable_scope()
        unified_users = [
            account for account in unified_users
            if account['telegram_id'] in manageable_tg_ids
            or account['web_id'] in manageable_web_ids
        ]
    total_users = len(unified_users)
    # Pending accounts are visible only to the super admin.
    pending_users = sum(1 for w in web_users if not w['approved']) if current_user['role'] == 'super_admin' else 0

    # --- Emails ------------------------------------------------------------
    # Single consistent rule everywhere:
    #   exp_date <  today_ist()  -> expired
    #   exp_date >= today_ist()  -> active
    today = expiry.today_ist()
    tomorrow_str = (today + timedelta(days=1)).strftime(DATE_FORMAT)

    total_emails = 0
    active_emails = 0
    expired_emails = 0
    tomorrow_emails = 0
    next7_emails = 0

    def _bump(expiry_date_str):
        nonlocal total_emails, active_emails, expired_emails, tomorrow_emails, next7_emails
        total_emails += 1
        if expiry.is_expiry_date_expired(expiry_date_str):
            expired_emails += 1
        else:
            active_emails += 1
        try:
            exp_obj = expiry.parse_expiry_date(expiry_date_str)
        except Exception:
            return
        if exp_obj == today + timedelta(days=1):
            tomorrow_emails += 1
        if today <= exp_obj <= today + timedelta(days=7):
            next7_emails += 1

    # Telegram emails (approved users only)
    for u in tg_users:
        for email in storage.get_user_assigned_emails_with_expired(u):
            if not _admin_can_use_email(email):
                continue
            _bump(storage.get_user_email_expiry(u, email))

    # Web emails: super admin sees all; sub-admin sees only approved,
    # Telegram-linked users in their assignment scope.
    visible_web_ids = None
    if current_user['role'] != 'super_admin':
        visible_web_ids = {user['id'] for user in web_users if user['approved'] and (
            user['telegram_id'] in manageable_telegram_users or
            user['id'] in _manageable_scope()[1]
        )}
    for wid, email_map in storage.get_all_web_user_email_assignments().items():
        if visible_web_ids is not None and wid not in visible_web_ids:
            continue
        if not isinstance(email_map, dict):
            continue
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            _bump(expiry_date)

    searches_today, recent_events, recent_searches = _get_dashboard_searches_and_events()

    return {
        'total_users': total_users,
        'pending_users': pending_users,
        'total_emails': total_emails,
        'active_emails': active_emails,
        'expired_emails': expired_emails,
        'tomorrow_emails': tomorrow_emails,
        'next7_emails': next7_emails,
        'searches_today': searches_today,
        'imap_ready': bool(os.getenv('EMAIL_USER') and os.getenv('EMAIL_PASS')),
        'recent_events': recent_events,
        'recent_searches': recent_searches,
    }


def _get_dashboard_details(current_user, metric_type):
    manageable_telegram, manageable_web = _manageable_scope()
    manageable_telegram = list(manageable_telegram)
    manageable_web = list(manageable_web)
    today = expiry.today_ist()
    today_str = today.strftime(DATE_FORMAT)
    tomorrow_str = (today + timedelta(days=1)).strftime(DATE_FORMAT)
    next7_str = (today + timedelta(days=7)).strftime(DATE_FORMAT)

    if metric_type in ('total_users', 'pending_users'):
        include_pending = (current_user['role'] == 'super_admin')
        all_accounts = storage.list_unified_accounts(include_pending=include_pending)
        results = []
        for account in all_accounts:
            tg_id = account.get('telegram_id')
            web_id = account.get('web_id')
            is_current_web = (web_id == current_user['id'])
            if current_user['role'] != 'super_admin' and not is_current_web:
                if (not tg_id or tg_id not in manageable_telegram) and (not web_id or web_id not in manageable_web):
                    continue
            status = 'approved' if account.get('approved') else 'pending'
            if metric_type == 'pending_users' and status != 'pending':
                continue

            username = account.get('username') or (f"user_{tg_id}" if tg_id else f"web_{web_id}")
            name = account.get('full_name') or username
            role = 'super_admin' if tg_id == ADMIN_ID else 'user'
            if web_id:
                w_user = storage.get_web_user_by_id(web_id)
                if w_user:
                    role = w_user.get('role', role)

            email_count = len(_combined_account_email_assignments(tg_id, web_id))
            detail_id = f"web_{web_id}" if web_id else str(tg_id)
            results.append({
                'id': detail_id,
                'username': username,
                'full_name': name,
                'web_id': storage.format_web_user_id(web_id) if web_id else None,
                'telegram_id': tg_id,
                'role': role,
                'status': status,
                'email_count': email_count,
                'created_at': account.get('created_at') or '—',
                'manage_url': url_for('user_detail', user_id=detail_id),
                'can_quick_approve': (status == 'pending' and current_user['role'] == 'super_admin'),
            })
        return {
            'metric': metric_type,
            'title': 'Pending Users' if metric_type == 'pending_users' else 'Total Users',
            'count': len(results),
            'full_url': url_for('users_page', status='pending' if metric_type == 'pending_users' else 'all'),
            'data_type': 'users',
            'items': results
        }

    elif metric_type in ('total_emails', 'active_emails', 'expired_emails', 'tomorrow_emails', 'next7_emails'):
        email_rows = []
        for uid in manageable_telegram:
            email_map = storage.get_all_telegram_user_email_assignments().get(uid, {})
            if not isinstance(email_map, dict):
                continue
            for email, exp_date_raw in email_map.items():
                if not _admin_can_use_email(email):
                    continue
                exp_date_norm = expiry.normalize_expiry_date(exp_date_raw)
                is_exp = expiry.is_user_email_expired(uid, email)
                status = 'expired' if is_exp else 'active'

                if metric_type == 'active_emails' and is_exp:
                    continue
                if metric_type == 'expired_emails' and not is_exp:
                    continue
                if metric_type == 'tomorrow_emails' and exp_date_norm != tomorrow_str:
                    continue
                if metric_type == 'next7_emails':
                    if not exp_date_norm or not (today_str <= exp_date_norm <= next7_str):
                        continue

                identity = get_user_display_identity(uid)
                email_rows.append({
                    'assignment_id': f"{uid}_{email}",
                    'email': email,
                    'user_id': uid,
                    'username': identity['username'],
                    'full_name': identity['full_name'],
                    'expiry_date': exp_date_norm,
                    'status': status,
                    'type': 'telegram',
                    'user_url': url_for('user_detail', user_id=str(uid)),
                    'can_quick_renew': True
                })

        for web_id in manageable_web:
            email_map = storage.get_web_user_email_assignments(web_id)
            if not isinstance(email_map, dict):
                continue
            for email, exp_date_raw in email_map.items():
                if not _admin_can_use_email(email):
                    continue
                exp_date_norm = expiry.normalize_expiry_date(exp_date_raw)
                try:
                    exp_obj = expiry.parse_expiry_date(exp_date_norm) if exp_date_norm else None
                    is_exp = bool(exp_obj and exp_obj < today)
                except Exception:
                    is_exp = False
                status = 'expired' if is_exp else 'active'

                if metric_type == 'active_emails' and is_exp:
                    continue
                if metric_type == 'expired_emails' and not is_exp:
                    continue
                if metric_type == 'tomorrow_emails' and exp_date_norm != tomorrow_str:
                    continue
                if metric_type == 'next7_emails':
                    if not exp_date_norm or not (today_str <= exp_date_norm <= next7_str):
                        continue

                wu = storage.get_web_user_by_id(web_id) or {}
                email_rows.append({
                    'assignment_id': f"web_{web_id}_{email}",
                    'email': email,
                    'user_id': f"web_{web_id}",
                    'username': wu.get('username') or f"web_{web_id}",
                    'full_name': wu.get('full_name') or wu.get('username') or 'Web User',
                    'expiry_date': exp_date_norm,
                    'status': status,
                    'type': 'web',
                    'user_url': url_for('user_detail', user_id=f"web_{web_id}"),
                    'can_quick_renew': True
                })

        titles = {
            'total_emails': 'All Assigned Emails',
            'active_emails': 'Active Emails',
            'expired_emails': 'Expired Emails',
            'tomorrow_emails': 'Emails Expiring Tomorrow',
            'next7_emails': 'Emails Expiring Next 7 Days'
        }
        filter_params = {
            'total_emails': 'all',
            'active_emails': 'active',
            'expired_emails': 'expired',
            'tomorrow_emails': 'tomorrow',
            'next7_emails': 'next7'
        }
        return {
            'metric': metric_type,
            'title': titles.get(metric_type, 'Emails'),
            'count': len(email_rows),
            'full_url': url_for('emails_page', filter=filter_params.get(metric_type, 'all')),
            'data_type': 'emails',
            'items': email_rows
        }

    elif metric_type == 'searches_today':
        today_prefix = datetime.now(IST).strftime('%Y-%m-%d')
        searches = []
        try:
            with get_db_connection() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT id, user_id, category, email, fetch_time, message, created_at, user_type, username, full_name, telegram_id "
                    "FROM access_logs WHERE created_at LIKE ? ORDER BY id DESC LIMIT 200",
                    (f"{today_prefix}%",)
                ).fetchall()
                for r in rows:
                    item = dict(r)
                    disp = item.get('full_name') or item.get('username') or f"User {item.get('user_id')}"
                    searches.append({
                        'id': item.get('id'),
                        'user_id': item.get('user_id'),
                        'display_name': disp,
                        'username': item.get('username') or '',
                        'email': item.get('email') or '',
                        'category': item.get('category') or 'Search',
                        'fetch_time': f"{(item.get('fetch_time') or 0):.2f}s",
                        'status': 'success',
                        'created_at': item.get('created_at') or ''
                    })
        except Exception as e:
            logger.warning(f"Error fetching searches today: {e}")
        return {
            'metric': metric_type,
            'title': "Today's Searches",
            'count': len(searches),
            'full_url': url_for('logs_page'),
            'data_type': 'searches',
            'items': searches
        }
    return {'metric': metric_type, 'title': 'Details', 'count': 0, 'full_url': url_for('dashboard'), 'data_type': 'empty', 'items': []}


@app.route('/dashboard')
@admin_required
def dashboard():
    current_user = get_web_user_by_id(session['user_id'])
    stats = _calculate_dashboard_stats(current_user)
    return render_template('dashboard.html', stats=stats)


@app.route('/api/dashboard/stats')
@admin_required
def api_dashboard_stats():
    current_user = get_web_user_by_id(session['user_id'])
    stats = _calculate_dashboard_stats(current_user)
    return jsonify(stats)


@app.route('/api/dashboard/details')
@admin_required
def api_dashboard_details():
    current_user = get_web_user_by_id(session['user_id'])
    metric_type = request.args.get('type', 'total_users')
    data = _get_dashboard_details(current_user, metric_type)
    return jsonify(data)


@app.route('/api/dashboard/quick-renew', methods=['POST'])
@admin_required
def api_dashboard_quick_renew():
    payload = request.get_json(silent=True) or request.form
    assignment_id = payload.get('assignment_id')
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        return jsonify({'ok': False, 'error': 'Invalid assignment identifier.'}), 400
    if not _email_action_allowed(user_id, email):
        return jsonify({'ok': False, 'error': 'You do not have permission to manage this email.'}), 403

    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        current_expiry = storage.get_web_user_email_expiry(web_id, email)
        if current_expiry:
            new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
            if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                return jsonify({'ok': True, 'email': email, 'new_expiry': new_expiry, 'message': f'Renewed {email} until {new_expiry}'})
    else:
        try:
            uid = int(user_id)
        except ValueError:
            return jsonify({'ok': False, 'error': 'Invalid user ID.'}), 400
        current_expiry = expiry.get_user_email_expiry(uid, email)
        if current_expiry:
            new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
            if expiry.set_user_email_expiry(uid, email, new_expiry):
                return jsonify({'ok': True, 'email': email, 'new_expiry': new_expiry, 'message': f'Renewed {email} until {new_expiry}'})
    return jsonify({'ok': False, 'error': 'Could not renew email.'}), 500


@app.route('/api/dashboard/quick-approve', methods=['POST'])
@admin_required
def api_dashboard_quick_approve():
    current_user = get_web_user_by_id(session['user_id'])
    if current_user['role'] != 'super_admin':
        return jsonify({'ok': False, 'error': 'Super admin access required for quick approval.'}), 403

    payload = request.get_json(silent=True) or request.form
    target_id = payload.get('user_id')
    if not target_id:
        return jsonify({'ok': False, 'error': 'Missing user identifier.'}), 400

    default_permissions = ['Household', 'Reset', 'Login Code', 'Verify Email']
    if str(target_id).startswith('web_'):
        try:
            web_uid = int(target_id[4:])
        except ValueError:
            return jsonify({'ok': False, 'error': 'Invalid web user ID.'}), 400
        with get_db_connection() as conn:
            conn.execute('UPDATE web_users SET permissions = ? WHERE id = ?', (json.dumps(default_permissions), web_uid))
        if storage.sync_account_approval('web', web_uid, True, 'web', session.get('user_id')):
            return jsonify({'ok': True, 'message': f'Approved Web ID {storage.format_web_user_id(web_uid)} with default permissions.'})
    else:
        try:
            tg_uid = int(target_id)
        except ValueError:
            return jsonify({'ok': False, 'error': 'Invalid Telegram user ID.'}), 400
        if storage.sync_account_approval('telegram', tg_uid, True, 'web', session.get('user_id')):
            permissions.set_user_permissions(tg_uid, default_permissions)
            return jsonify({'ok': True, 'message': f'Approved Telegram user {tg_uid} with default permissions.'})

    return jsonify({'ok': False, 'error': 'Failed to approve account.'}), 500

# ---------------------- Users Management ----------------------
@app.route('/users')
@admin_required
def users_page():
    query = request.args.get('q', '')
    status_filter = request.args.get('status', 'all')
    current_user = get_web_user_by_id(session['user_id'])
    grantable_permissions = get_current_admin_permissions()
    manageable_telegram_users = set(storage.list_telegram_user_ids()) if current_user['role'] == 'super_admin' else set(
        permissions.get_manageable_users(get_current_telegram_id(), include_self=True) if get_current_telegram_id() else []
    )
    user_list = []
    # Pending Telegram accounts must remain visible so an admin can approve
    # them from the web directory. Scope filtering below still applies to
    # sub-admins.
    for account in storage.list_unified_accounts(include_pending=True):
        tg_id = account['telegram_id']
        web_id = account['web_id']
        is_current_web_account = web_id == current_user['id']
        if current_user['role'] != 'super_admin' and not is_current_web_account:
            if (not tg_id or tg_id not in manageable_telegram_users) and web_id not in _manageable_scope()[1]:
                continue
        if tg_id == ADMIN_ID and current_user['role'] != 'super_admin' and not is_current_web_account:
            continue
        username = account['username'] or (f'user_{tg_id}' if tg_id else f'web_{web_id}')
        name = account['full_name'] or username
        role = 'super_admin' if tg_id == ADMIN_ID else 'user'
        if web_id:
            web = storage.get_web_user_by_id(web_id)
            role = (web or {}).get('role', role)
        status = 'approved' if account['approved'] else 'pending'
        searchable = f"{account['id']} {tg_id or ''} {web_id or ''} {username} {name}".lower()
        if query.lower() not in searchable or (status_filter != 'all' and status_filter != status):
            continue
        email_count = len(_combined_account_email_assignments(tg_id, web_id))
        # Linked accounts enter the Web detail branch, which can display both
        # legacy Telegram and Web assignment rows.
        detail_id = f'web_{web_id}' if web_id else str(tg_id)
        created_val = account.get('created_at')
        if web_id:
            web = storage.get_web_user_by_id(web_id)
            if web:
                role = web.get('role', role)
                if not created_val or created_val == 'N/A':
                    created_val = web.get('created_at')
        elif tg_id:
            if not created_val or created_val == 'N/A':
                created_val = storage.get_user_approved_at(tg_id)
        formatted_created = _format_created_at(created_val)
        user_list.append({'id': detail_id, 'full_name': name,
                          'username': username, 'web_id': storage.format_web_user_id(web_id) if web_id else None,
                          'telegram_id': tg_id, 'role': role, 'status': status,
                          'email_count': email_count, 'created_at': formatted_created, 'unified_id': account['id']})

    return render_template('users.html', users=user_list, query=query, status=status_filter, grantable_permissions=grantable_permissions)

@app.route('/users/approve-by-username', methods=['POST'])
@admin_required
def approve_user_by_username():
    """Approve any web account by username or stable Web ID."""
    lookup = (request.form.get('username') or request.form.get('web_id') or '').strip()
    if not lookup:
        flash('Enter a username or Web ID to approve.', 'danger')
        return redirect(url_for('users_page'))

    current_user = get_web_user_by_id(session['user_id'])
    normalized_id = lookup.upper().replace('-', '')
    query = 'SELECT id, username, approved FROM web_users WHERE lower(username) = lower(?) OR (id = ? AND ? LIKE ?)'
    params = [lookup.lstrip('@'), None, normalized_id, 'WEB%']
    if normalized_id.startswith('WEB') and normalized_id[3:].isdigit():
        params[1] = int(normalized_id[3:])

    permission_keys = ['Household', 'Reset', 'Login Code', 'Verification Code', 'Verification Code After Login', 'Verify Email', 'TV Login', 'API Access']
    requested_permissions = list(dict.fromkeys(request.form.getlist('permissions')))
    if current_user['role'] == 'super_admin':
        granted_permissions = [p for p in requested_permissions if p in permission_keys]
    else:
        own_permissions = get_current_admin_permissions()
        if any(p not in own_permissions for p in requested_permissions):
            flash('You can only provide permissions assigned to you.', 'danger')
            return redirect(url_for('users_page'))
        granted_permissions = requested_permissions

    with get_db_connection() as conn:
        row = conn.execute(query, params).fetchone()
        if not row:
            flash('No web account was found with that username or Web ID.', 'danger')
            return redirect(url_for('users_page'))
        if row[2]:
            flash('That user is already approved.', 'info')
            return redirect(url_for('users_page'))
        conn.execute('UPDATE web_users SET permissions = ? WHERE id = ?', (json.dumps(granted_permissions), row[0]))

    if not storage.sync_account_approval('web', row[0], True, 'web', session.get('user_id')):
        flash('The account could not be approved.', 'danger')
        return redirect(url_for('users_page'))

    flash(f'User @{row[1]} ({storage.format_web_user_id(row[0])}) approved successfully.', 'success')
    return redirect(url_for('users_page'))

@app.route('/users/<user_id>')
@admin_required
def user_detail(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to view this user.', 'danger')
            return redirect(url_for('users_page'))
        conn = get_db_connection()
        c = conn.cursor()
        c.execute('SELECT id, username, full_name, role, approved, telegram_id, permissions, created_at FROM web_users WHERE id = ?', (web_id,))
        row = c.fetchone()
        conn.close()
        if not row:
            flash('User not found.', 'danger')
            return redirect(url_for('users_page'))
        target = {
            'id': f"web_{row[0]}",
            'username': row[1],
            'full_name': row[2],
            'role': row[3],
            'status': 'approved' if row[4] else 'pending',
            'telegram_id': row[5],
            'permissions': _effective_web_permissions(web_id, {
                'telegram_id': row[5],
                'permissions': _safe_permissions(row[6]),
            }),
            'created_at': _format_created_at(row[7]),
        }
        # Include legacy Telegram rows as well as Web rows. Compatibility
        # migrations can contain the same assignment in both tables.
        emails = []
        email_map = _combined_account_email_assignments(row[5], web_id)
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            try:
                exp_date = expiry.parse_expiry_date(expiry_date)
                status = 'expired' if exp_date < expiry.today_ist() else 'active'
            except:
                status = 'active'
            emails.append({
                'id': f"web_{web_id}_{email}",
                'email_norm': email,
                'expiry_date': expiry_date,
                'status': status
            })
        emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')

        perm_dict = {p: True for p in target['permissions']}
        permissions_list = {
            'Household': 'Household',
            'Reset': 'Reset',
            'Login Code': 'Login Code',
            'Verification Code': 'Verification Code',
            'Verification Code After Login': 'Verification Code After Login',
            'Verify Email': 'Verify Email',
            'TV Login': 'TV Login',
            'API Access': 'API Access'
        }
        perms_for_template = {}
        for key, label in permissions_list.items():
            perms_for_template[key] = {'label': label, 'enabled': key in perm_dict}
        return render_template('user_detail.html',
                               target=target,
                               emails=emails,
                               perms=perms_for_template,
                               default_expiry=(expiry.today_ist() + timedelta(days=30)).strftime(DATE_FORMAT),
                               searches=[])
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        # Authorization check
        current_user = get_web_user_by_id(session['user_id'])
        if current_user['role'] == 'super_admin':
            manageable = storage.list_telegram_user_ids()
        else:
            tg_id = get_current_telegram_id()
            manageable = permissions.get_manageable_users(tg_id, include_self=True) if tg_id else []
        if uid not in manageable:
            flash('You do not have permission to view this user.', 'danger')
            return redirect(url_for('users_page'))

        target = {'id': uid}
        telegram_user = storage.get_telegram_user(uid)
        if telegram_user:
            identity = get_user_display_identity(uid)
            target['full_name'] = identity['full_name']
            target['username'] = identity['username']
            target['role'] = 'super_admin' if uid == ADMIN_ID else ('admin' if uid in storage.SUB_ADMIN_USERS else 'user')
            target['status'] = 'active' if telegram_user['active'] else 'pending'
            target['created_at'] = _format_created_at(telegram_user.get('approved_at') or storage.get_user_approved_at(uid))
        else:
            flash('User not found.', 'danger')
            return redirect(url_for('users_page'))

        emails = []
        for email in storage.get_user_assigned_emails_with_expired(uid):
            expiry_date = expiry.normalize_expiry_date(storage.get_user_email_expiry(uid, email))
            emails.append({
                'id': f"{uid}_{email}",
                'email_norm': email,
                'expiry_date': expiry_date,
                'status': 'expired' if expiry.is_user_email_expired(uid, email) else 'active'
            })
        emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')

        perms = permissions.get_user_permissions(uid)
        perm_dict = {p: True for p in perms}
        permissions_list = {
            'Household': 'Household',
            'Reset': 'Reset',
            'Login Code': 'Login Code',
            'Verification Code': 'Verification Code',
            'Verification Code After Login': 'Verification Code After Login',
            'Verify Email': 'Verify Email',
            'TV Login': 'TV Login',
            'API Access': 'API Access'
        }
        perms_for_template = {}
        for key, label in permissions_list.items():
            perms_for_template[key] = {'label': label, 'enabled': key in perm_dict}
        searches = []
        return render_template('user_detail.html',
                               target=target,
                               emails=emails,
                               perms=perms_for_template,
                               default_expiry=(expiry.today_ist() + timedelta(days=30)).strftime(DATE_FORMAT),
                               searches=searches)

@app.route('/users/<user_id>/reset-password', methods=['POST'])
@admin_required
def reset_web_user_password(user_id):
    if not _is_web_user_id(user_id) or not _is_manageable_user(user_id):
        flash('You do not have permission to reset this user password.', 'danger')
        return redirect(url_for('users_page'))

    web_id = _get_web_user_id(user_id)
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if not is_strong_password(new_password):
        flash('Password must be at least 8 characters and include uppercase, lowercase, a digit, and a special character.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))
    if new_password != confirm_password:
        flash('The new passwords do not match.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))

    with get_db_connection() as conn:
        updated = conn.execute(
            'UPDATE web_users SET password_hash = ? WHERE id = ?',
            (generate_password_hash(new_password), web_id),
        ).rowcount
    if not updated:
        flash('User not found.', 'danger')
    else:
        flash('Web user password reset successfully. The username and account data were preserved.', 'success')
    return redirect(url_for('user_detail', user_id=user_id))

def _is_manageable_user(user_id):
    current_user = get_web_user_by_id(session['user_id'])
    if current_user['role'] == 'super_admin':
        if isinstance(user_id, int) or str(user_id).isdigit():
            return storage.get_telegram_user(int(user_id)) is not None
        web_id = _get_web_user_id(user_id)
        return web_id is not None and get_web_user_by_id(web_id) is not None
    telegram_ids, web_ids = _manageable_scope()
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        return web_id in web_ids
    try:
        return int(user_id) in telegram_ids
    except (TypeError, ValueError):
        return False

def _is_web_user_id(user_id_str):
    return _get_web_user_id(user_id_str) is not None

def _get_web_user_id(user_id_str):
    parts = str(user_id_str).split('_')
    if len(parts) == 2 and parts[0] == 'web' and parts[1].isdigit() and int(parts[1]) > 0:
        return int(parts[1])
    return None

def _safe_permissions(value):
    try:
        parsed = json.loads(value) if value else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []

@app.route('/users/<user_id>/status', methods=['POST'])
@admin_required
def update_user_status(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if web_id is None or not _is_manageable_user(user_id):
            flash('You do not have permission to update this user.', 'danger')
            return redirect(url_for('users_page'))
        status = request.form.get('status', 'pending')
        approved = 1 if status == 'approved' else 0
        if not storage.sync_account_approval('web', web_id, approved, 'web', session.get('user_id')):
            flash('Web user not found.', 'danger')
            return redirect(url_for('users_page'))
        flash(f'Web user status updated to {status}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid) or uid == ADMIN_ID:
            flash('You do not have permission to update this user.', 'danger')
            return redirect(url_for('users_page'))
        status = request.form.get('status', 'active')
        if status not in ('active', 'pending', 'blocked', 'rejected'):
            flash('Invalid user status.', 'danger')
            return redirect(url_for('user_detail', user_id=user_id))
        if not storage.sync_account_approval('telegram', uid, status == 'active', 'web', session.get('user_id')):
            flash('Telegram user not found.', 'danger')
            return redirect(url_for('users_page'))
        flash(f'User status updated to {status}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/delete', methods=['POST'])
@admin_required
def delete_user_route(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to delete this user.', 'danger')
            return redirect(url_for('users_page'))
        from email_bot import web_dispatch
        if web_dispatch.remove_user('web', web_id):
            flash('Web user and all assignments removed successfully.', 'success')
        else:
            flash('Could not remove web user.', 'danger')
        return redirect(url_for('users_page'))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid) or uid == ADMIN_ID:
            flash('You do not have permission to delete this user.', 'danger')
            return redirect(url_for('users_page'))
        from email_bot import web_dispatch
        if web_dispatch.remove_user('telegram', uid):
            flash('User and all assignments removed successfully.', 'success')
        else:
            flash('Could not remove user.', 'danger')
        return redirect(url_for('users_page'))

@app.route('/users/<user_id>/role', methods=['POST'])
@admin_required
def update_user_role(user_id):
    current_admin = get_web_user_by_id(session['user_id'])
    if (not current_admin or current_admin.get('role') != 'super_admin') and get_current_telegram_id() != ADMIN_ID:
        flash('Only the super admin can update roles.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        role = request.form.get('role', 'user')
        if role not in ('user', 'admin'):
            flash('Only user and admin roles can be assigned here.', 'danger')
            return redirect(url_for('user_detail', user_id=user_id))
        with get_db_connection() as conn:
            updated = conn.execute(
                'UPDATE web_users SET role = ? WHERE id = ? AND role != "super_admin"',
                (role, web_id),
            ).rowcount
        if not updated:
            flash('Web user not found or cannot be modified.', 'danger')
        else:
            linked_user = get_web_user_by_id(web_id)
            telegram_id = normalize_telegram_id(linked_user.get('telegram_id')) if linked_user else None
            if telegram_id is not None:
                if role == 'admin':
                    storage.SUB_ADMIN_USERS.add(telegram_id)
                else:
                    storage.SUB_ADMIN_USERS.discard(telegram_id)
                storage.save_sub_admin_users()
                permissions.update_user_commands(telegram_id)
            flash(f'Web user role updated to {role}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    try:
        uid = int(user_id)
    except ValueError:
        flash('Invalid user ID.', 'danger')
        return redirect(url_for('users_page'))
    role = request.form.get('role', 'user')
    if role not in ('user', 'admin'):
        flash('Invalid role.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))
    with get_db_connection() as conn:
        conn.execute('UPDATE web_users SET role = ? WHERE telegram_id = ?', (role, uid))
    if role == 'admin':
        storage.SUB_ADMIN_USERS.add(uid)
    else:
        storage.SUB_ADMIN_USERS.discard(uid)
    storage.save_sub_admin_users()
    flash('User role updated.', 'success')
    return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/permission', methods=['POST'])
@admin_required
def update_user_permission(user_id):
    permission = request.form.get('permission_key', '').strip()
    allowed = {'Household', 'Reset', 'Login Code', 'Verification Code', 'Verification Code After Login', 'Verify Email', 'TV Login', 'API Access'}
    if permission not in allowed:
        return jsonify({'ok': False, 'error': 'Invalid permission'}), 400

    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if web_id is None or not _is_manageable_user(user_id):
            return jsonify({'ok': False, 'error': 'Permission denied'}), 403
        current_user = get_web_user_by_id(session['user_id'])
        if current_user['role'] != 'super_admin':
            if permission not in get_current_admin_permissions():
                return jsonify({'ok': False, 'error': 'You can only grant permissions assigned to you.'}), 403
        conn = get_db_connection()
        c = conn.cursor()
        c.execute('SELECT telegram_id, permissions FROM web_users WHERE id = ?', (web_id,))
        row = c.fetchone()
        if not row:
            conn.close()
            return jsonify({'ok': False, 'error': 'User not found'}), 404
        telegram_id = normalize_telegram_id(row[0])
        if telegram_id is not None and storage.get_telegram_user(telegram_id) is not None:
            perms = list(dict.fromkeys(permissions.get_user_permissions(telegram_id)))
        else:
            perms = _safe_permissions(row[1])
        if permission in perms:
            perms.remove(permission)
            enabled = False
        else:
            perms.append(permission)
            enabled = True
        c.execute('UPDATE web_users SET permissions = ? WHERE id = ?', (json.dumps(perms), web_id))
        conn.commit()
        conn.close()
        if telegram_id is not None and storage.get_telegram_user(telegram_id) is not None:
            telegram_data = storage.APPROVED_USERS.get(telegram_id)
            if isinstance(telegram_data, dict):
                telegram_data['permissions'] = perms
                storage.save_approved_users()
        return jsonify({'ok': True, 'enabled': enabled})
    else:
        try:
            uid = int(user_id)
        except ValueError:
            return jsonify({'ok': False, 'error': 'Invalid user ID'}), 400
        if not _is_manageable_user(uid):
            return jsonify({'ok': False, 'error': 'Permission denied'}), 403
        data = storage.APPROVED_USERS.get(uid)
        if not isinstance(data, dict):
            return jsonify({'ok': False, 'error': 'User not found'}), 404
        perms = data.setdefault('permissions', [])
        if permission in perms:
            perms.remove(permission)
            enabled = False
        else:
            perms.append(permission)
            enabled = True
        storage.save_approved_users()
        linked_web = storage.get_web_user_id_for_telegram_id(uid)
        if linked_web is not None:
            storage.set_web_user_permissions(linked_web, perms)
        return jsonify({'ok': True, 'enabled': enabled})

# ---------------------- Email Assignment Actions (support both types) ----------------------
def _assignment_confirmation_hash(token):
    return hashlib.sha256(str(token).encode('utf-8')).hexdigest()


def _create_assignment_confirmation(actor_id, target_type, target_id, emails, expiry_date):
    """Store the assignment snapshot server-side for a short, one-use confirmation."""
    token = secrets.token_urlsafe(32)
    now = datetime.utcnow()
    now_text = now.isoformat(timespec='seconds')
    expires_text = (now + timedelta(minutes=10)).isoformat(timespec='seconds')
    payload = json.dumps({
        'emails': sorted(set(emails)),
        'expiry_date': expiry_date,
    }, separators=(',', ':'))
    with get_db_connection() as conn:
        conn.execute(
            'DELETE FROM assignment_confirmations WHERE expires_at < ? OR used_at IS NOT NULL',
            (now_text,),
        )
        conn.execute(
            '''INSERT INTO assignment_confirmations
               (token_hash, actor_id, target_type, target_id, payload_json,
                expires_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)''',
            (_assignment_confirmation_hash(token), int(actor_id), target_type,
             str(target_id), payload, expires_text, now_text),
        )
    return token


def _consume_assignment_confirmation(token, actor_id, target_type, target_id):
    """Atomically consume a valid confirmation token and return its snapshot."""
    if not token:
        return None
    token_hash = _assignment_confirmation_hash(token)
    now_text = datetime.utcnow().isoformat(timespec='seconds')
    with get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        row = conn.execute(
            '''SELECT payload_json FROM assignment_confirmations
               WHERE token_hash = ? AND actor_id = ? AND target_type = ?
                 AND target_id = ? AND used_at IS NULL AND expires_at >= ?''',
            (token_hash, int(actor_id), target_type, str(target_id), now_text),
        ).fetchone()
        if not row:
            conn.rollback()
            return None
        updated = conn.execute(
            'UPDATE assignment_confirmations SET used_at = ? '
            'WHERE token_hash = ? AND used_at IS NULL',
            (now_text, token_hash),
        )
        if updated.rowcount != 1:
            conn.rollback()
            return None
    try:
        payload = json.loads(row[0])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _assignment_expiry_from_form():
    """Return a normalized expiry date selected in the Web assignment form."""
    duration = (request.form.get('expiry_duration') or '30').strip().lower()

    if duration == 'custom_months':
        try:
            months = int((request.form.get('custom_months') or '').strip())
        except (TypeError, ValueError):
            return None
        if not 1 <= months <= 24:
            return None
        return (expiry.today_ist() + timedelta(days=months * 30)).strftime(DATE_FORMAT)

    if duration == 'custom_date':
        return expiry.normalize_expiry_date(request.form.get('expiry_date'))

    try:
        days = int(duration)
    except (TypeError, ValueError):
        return None
    if days not in (30, 60, 90, 180):
        return None
    return (expiry.today_ist() + timedelta(days=days)).strftime(DATE_FORMAT)


def _web_duplicate_warning_rows(duplicates):
    """Convert shared duplicate ownership data into rows for the Web warning."""
    rows = []
    for email, owners in (duplicates or {}).items():
        for owner_id, owner_expiry in owners:
            owner_id = str(owner_id)
            if owner_id.startswith('web_'):
                web_owner = get_web_user_by_id(int(owner_id[4:]))
                username = web_owner.get('username') if web_owner else owner_id
                full_name = web_owner.get('full_name') if web_owner else ''
                owner_label = owner_id
            else:
                try:
                    telegram_owner = get_user_display_identity(int(owner_id))
                except (TypeError, ValueError):
                    telegram_owner = {}
                username = telegram_owner.get('username') or owner_id
                full_name = telegram_owner.get('full_name') or ''
                owner_label = f'Telegram {owner_id}'
            rows.append({
                'email_norm': email,
                'username': username,
                'full_name': full_name,
                'owner_label': owner_label,
                'expiry_date': owner_expiry,
            })
    return rows


@app.route('/users/<user_id>/assign', methods=['POST'])
@admin_required
def assign_user_emails(user_id):
    confirmation_token = request.form.get('confirmation_token', '').strip()
    confirmed = False
    confirmed_payload = None
    expiry_date = _assignment_expiry_from_form()

    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        if confirmation_token:
            confirmed_payload = _consume_assignment_confirmation(
                confirmation_token, session['user_id'], 'web', web_id
            )
            confirmed = confirmed_payload is not None
            if not confirmed:
                flash('That confirmation has expired, already been used, or is invalid.', 'danger')
                return redirect(url_for('user_detail', user_id=user_id))
            expiry_date = expiry.normalize_expiry_date(confirmed_payload.get('expiry_date'))
        if not expiry_date:
            flash('Choose a valid expiry duration, month count, or calendar date.', 'danger')
            return redirect(url_for('user_detail', user_id=user_id))
        emails = (confirmed_payload.get('emails', []) if confirmed
                  else utils.parse_admin_emails(request.form.get('emails', '')))
        emails = _authorized_email_list(emails)
        duplicates = permissions.find_duplicate_email_assignments(emails, exclude_user_id=f'web_{web_id}')
        if duplicates and not confirmed:
            target = get_web_user_by_id(web_id)
            return render_template(
                'confirm_override.html',
                target={'id': f'web_{web_id}', 'username': target.get('username', f'web_{web_id}')},
                duplicates=_web_duplicate_warning_rows(duplicates),
                expiry=expiry_date,
                emails_text='\n'.join(emails),
                confirmation_token=_create_assignment_confirmation(
                    session['user_id'], 'web', web_id, emails, expiry_date
                ),
            )
        assignments = [(email, expiry_date) for email in emails]
        added, already, invalid = storage.assign_web_user_emails_bulk(
            web_id, assignments, allow_duplicates=confirmed
        )
        flash(f'Added {len(added)} email(s); already assigned {len(already)}; invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        if confirmation_token:
            confirmed_payload = _consume_assignment_confirmation(
                confirmation_token, session['user_id'], 'telegram', uid
            )
            confirmed = confirmed_payload is not None
            if not confirmed:
                flash('That confirmation has expired, already been used, or is invalid.', 'danger')
                return redirect(url_for('user_detail', user_id=user_id))
            expiry_date = expiry.normalize_expiry_date(confirmed_payload.get('expiry_date'))
        if not expiry_date:
            flash('Choose a valid expiry duration, month count, or calendar date.', 'danger')
            return redirect(url_for('user_detail', user_id=user_id))
        emails = (confirmed_payload.get('emails', []) if confirmed
                  else utils.parse_admin_emails(request.form.get('emails', '')))
        emails = _authorized_email_list(emails)
        duplicates = permissions.find_duplicate_email_assignments(emails, exclude_user_id=uid)
        if duplicates and not confirmed:
            target = get_user_display_identity(uid)
            return render_template(
                'confirm_override.html',
                target={'id': uid, 'username': target.get('username', str(uid))},
                duplicates=_web_duplicate_warning_rows(duplicates),
                expiry=expiry_date,
                emails_text='\n'.join(emails),
                confirmation_token=_create_assignment_confirmation(
                    session['user_id'], 'telegram', uid, emails, expiry_date
                ),
            )
        assignments = [(email, expiry_date) for email in emails]
        added, already, invalid = expiry.assign_emails_to_user_bulk(
            uid, assignments, allow_duplicates=confirmed
        )
        flash(f'Added {len(added)} email(s); already assigned {len(already)}; invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/bulk-remove', methods=['POST'])
@admin_required
def bulk_remove_user_emails(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        emails = _authorized_email_list(utils.parse_admin_emails(request.form.get('emails', '')))
        removed = sum(storage.remove_web_user_email(web_id, email) for email in emails)
        flash(f'Removed {removed} email(s).', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        emails = _authorized_email_list(utils.parse_admin_emails(request.form.get('emails', '')))
        removed = sum(expiry.remove_email_from_user(uid, email) for email in emails)
        flash(f'Removed {removed} email(s).', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/bulk-expiry', methods=['POST'])
@admin_required
def bulk_update_user_expiry(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        mode = request.form.get('mode', 'shared')
        raw_lines = request.form.get('emails', '')
        if mode == 'per_line':
            updates, invalid = expiry.parse_bulk_expiry_updates(raw_lines)
        else:
            shared_date = expiry.normalize_expiry_date(request.form.get('expiry_date'))
            emails = utils.parse_admin_emails(raw_lines)
            updates = [(email, shared_date) for email in emails] if shared_date else []
            invalid = [] if shared_date else emails
        updates = [(email, date) for email, date in updates if _admin_can_use_email(email)]
        changed = 0
        for email, date in updates:
            if storage.set_web_user_email_expiry(web_id, email, date):
                changed += 1
        flash(f'Updated {changed} email expiry date(s); invalid {len(invalid)}; not assigned {max(0, len(updates) - changed)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        mode = request.form.get('mode', 'shared')
        raw_lines = request.form.get('emails', '')
        if mode == 'per_line':
            updates, invalid = expiry.parse_bulk_expiry_updates(raw_lines)
        else:
            shared_date = expiry.normalize_expiry_date(request.form.get('expiry_date'))
            emails = utils.parse_admin_emails(raw_lines)
            updates = [(email, shared_date) for email in emails] if shared_date else []
            invalid = [] if shared_date else emails
        updates = [(email, date) for email, date in updates if _admin_can_use_email(email)]
        changed = sum(expiry.set_user_email_expiry(uid, email, date) for email, date in updates)
        flash(f'Updated {changed} email expiry date(s); invalid {len(invalid)}; not assigned {max(0, len(updates) - changed)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/replace', methods=['POST'])
@admin_required
def replace_user_emails(user_id):
    if _is_web_user_id(user_id):
        current_user = get_web_user_by_id(session.get('user_id'))
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        replacements, invalid = expiry.parse_email_replacement_pairs(request.form.get('replacements', ''))
        changed = 0
        skipped = []
        override = request.form.get('override') == '1'
        for old, new in replacements:
            if current_user['role'] != 'super_admin' and (
                not _admin_can_use_email(old) or not _admin_can_use_email(new)
            ):
                skipped.append(f'{old}: administrator cannot use the old or new address')
                continue
            if current_user['role'] != 'super_admin' and storage.get_web_user_email_expiry(web_id, new) is not None:
                skipped.append(f'{old}: administrator cannot use one of the addresses')
                continue
            ok, reason = storage.replace_web_user_email(web_id, old, new, override=override)
            if ok:
                changed += 1
            else:
                skipped.append(f'{old}: {reason}')
        message = f'Replaced {changed} email(s); invalid {len(invalid)}; skipped {len(skipped)}.'
        flash(message, 'success' if not skipped and not invalid else 'warning')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        replacements, invalid = expiry.parse_email_replacement_pairs(request.form.get('replacements', ''))
        replacements = [(old, new) for old, new in replacements
                        if _admin_can_use_email(old) and _admin_can_use_email(new)]
        allow_duplicates = request.form.get('override') == '1'
        changed = sum(
            expiry.replace_user_email(uid, old, new, allow_duplicates=allow_duplicates)
            for old, new in replacements
        )
        flash(f'Replaced {changed} email(s); invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

# ---------------------- Email Management (list all) ----------------------
def _parse_assignment_id(assignment_id):
    if not assignment_id:
        return None, None
    if isinstance(assignment_id, str):
        if assignment_id.startswith('web_'):
            parts = assignment_id.split('_', 2)
            if len(parts) == 3:
                return f"web_{parts[1]}", parts[2]
            return None, None
        elif '_' in assignment_id:
            user_id_str, email = assignment_id.split('_', 1)
            try:
                return int(user_id_str), email
            except ValueError:
                return None, None
    return None, None

@app.route('/emails')
@admin_required
def emails_page():
    query = request.args.get('q', '').strip().lower()
    filter_key = request.args.get('filter', 'all')
    current_user = get_web_user_by_id(session['user_id'])
    manageable_telegram, manageable_web = _manageable_scope()
    manageable_telegram = list(manageable_telegram)
    manageable_web = list(manageable_web)
    rows = []
    # Telegram emails
    for uid in manageable_telegram:
        email_map = storage.get_all_telegram_user_email_assignments().get(uid, {})
        if not isinstance(email_map, dict):
            continue
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            expiry_date = expiry.normalize_expiry_date(expiry_date)
            if query and query not in str(email).lower() and query not in str(uid).lower():
                continue
            if filter_key == 'active' and expiry.is_user_email_expired(uid, email):
                continue
            if filter_key == 'expired' and not expiry.is_user_email_expired(uid, email):
                continue
            if filter_key == 'tomorrow':
                tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
                if expiry.normalize_expiry_date(expiry_date) != tomorrow_str:
                    continue
            if filter_key == 'next7':
                today_str = expiry.today_ist().strftime(DATE_FORMAT)
                end_date_str = (expiry.today_ist() + timedelta(days=7)).strftime(DATE_FORMAT)
                if not expiry_date or not (today_str <= expiry_date <= end_date_str):
                    continue
            identity = get_user_display_identity(uid)
            username = identity['username']
            full_name = identity['full_name']
            linked_web = storage.get_web_user_id_for_telegram_id(uid)
            if linked_web:
                wu = storage.get_web_user_by_id(linked_web)
                if wu and wu.get('username'):
                    full_name = f"{full_name} • 🌐 {wu['username']}"
            rows.append({
                'id': f"{uid}_{email}",
                'email_norm': email,
                'user_id': uid,
                'username': username,
                'full_name': full_name,
                'expiry_date': expiry_date,
                'status': 'expired' if expiry.is_user_email_expired(uid, email) else 'active',
                'type': 'telegram'
            })
    # Web emails
    for web_id in manageable_web:
        email_map = storage.get_web_user_email_assignments(web_id)
        if not isinstance(email_map, dict):
            continue
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            expiry_date = expiry.normalize_expiry_date(expiry_date)
            if query and query not in str(email).lower() and query not in str(web_id).lower():
                continue
            try:
                exp_date = expiry.parse_expiry_date(expiry_date) if expiry_date else None
                status = 'expired' if exp_date and exp_date < expiry.today_ist() else 'active'
            except:
                status = 'active'
            if filter_key == 'active' and status != 'active':
                continue
            if filter_key == 'expired' and status != 'expired':
                continue
            if filter_key == 'tomorrow':
                tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
                if expiry.normalize_expiry_date(expiry_date) != tomorrow_str:
                    continue
            if filter_key == 'next7':
                today_str = expiry.today_ist().strftime(DATE_FORMAT)
                end_date_str = (expiry.today_ist() + timedelta(days=7)).strftime(DATE_FORMAT)
                if not expiry_date or not (today_str <= expiry_date <= end_date_str):
                    continue
            conn = get_db_connection()
            c = conn.cursor()
            c.execute('SELECT username, full_name FROM web_users WHERE id = ?', (web_id,))
            row = c.fetchone()
            conn.close()
            username = row[0] if row else f'web_{web_id}'
            full_name = row[1] if row else ''
            linked_tg = storage.get_telegram_id_for_web_user(web_id)
            if linked_tg:
                tg_name = permissions.get_user_display_name(linked_tg)
                full_name = f"{tg_name or full_name} • 🌐 {username}"
            rows.append({
                'id': f"web_{web_id}_{email}",
                'email_norm': email,
                'user_id': f"web_{web_id}",
                'username': username,
                'full_name': full_name,
                'expiry_date': expiry_date,
                'status': status,
                'type': 'web'
            })
    rows.sort(key=lambda x: x['expiry_date'] or '9999-12-31')
    return render_template('emails.html', rows=rows, today=datetime.now(IST).strftime(DATE_FORMAT), q=query, filter_key=filter_key)

@app.route('/emails/bulk-action', methods=['POST'])
@admin_required
def bulk_email_action():
    bulk_action = request.form.get('bulk_action')
    assignment_ids = request.form.getlist('assignment_ids')
    bulk_expiry_date = request.form.get('bulk_expiry_date')
    current_user = get_web_user_by_id(session['user_id'])
    manageable_telegram, manageable_web = _manageable_scope()

    if not assignment_ids:
        flash('No emails selected.', 'warning')
        return redirect(url_for('emails_page'))

    changed = 0
    for assignment_id in assignment_ids:
        user_id, email = _parse_assignment_id(assignment_id)
        if not user_id or not email:
            continue
        if not _email_action_allowed(user_id, email):
            continue
        web_id = _get_web_user_id(user_id)
        if web_id is not None:
            if web_id not in manageable_web:
                continue
            if bulk_action == 'remove':
                if storage.remove_web_user_email(web_id, email):
                    changed += 1
            elif bulk_action == 'renew':
                current_expiry = storage.get_web_user_email_expiry(web_id, email)
                if current_expiry:
                    new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
                    if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                        changed += 1
            elif bulk_action == 'expiry' and bulk_expiry_date:
                if storage.set_web_user_email_expiry(web_id, email, bulk_expiry_date):
                    changed += 1
        else:
            uid = int(user_id)
            if uid not in manageable_telegram:
                continue
            if bulk_action == 'remove':
                if expiry.remove_email_from_user(uid, email):
                    changed += 1
            elif bulk_action == 'renew':
                current_expiry = expiry.get_user_email_expiry(uid, email)
                if current_expiry:
                    new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
                    if expiry.set_user_email_expiry(uid, email, new_expiry):
                        changed += 1
            elif bulk_action == 'expiry' and bulk_expiry_date:
                if expiry.set_user_email_expiry(uid, email, bulk_expiry_date):
                    changed += 1

    flash(f'Applied bulk action to {changed} email(s).', 'success')
    return redirect(url_for('emails_page'))

@app.route('/emails/update-expiry/<assignment_id>', methods=['POST'])
@admin_required
def update_assignment_expiry(assignment_id):
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        flash('Invalid assignment.', 'danger')
        return redirect(url_for('emails_page'))
    if not _email_action_allowed(user_id, email):
        flash('You are not allowed to manage this email.', 'danger')
        return redirect(url_for('emails_page'))
    new_expiry = request.form.get('expiry_date')
    if not new_expiry:
        flash('Expiry date required.', 'danger')
        return redirect(url_for('emails_page'))
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        if storage.set_web_user_email_expiry(web_id, email, new_expiry):
            flash('Expiry updated.', 'success')
        else:
            flash('Could not update expiry.', 'danger')
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('emails_page'))
        if expiry.set_user_email_expiry(uid, email, new_expiry):
            flash('Expiry updated.', 'success')
        else:
            flash('Could not update expiry.', 'danger')
    return redirect(url_for('emails_page'))

@app.route('/emails/renew/<assignment_id>', methods=['POST'])
@admin_required
def renew_assignment(assignment_id):
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        flash('Invalid assignment.', 'danger')
        return redirect(url_for('emails_page'))
    if not _email_action_allowed(user_id, email):
        flash('You are not allowed to manage this email.', 'danger')
        return redirect(url_for('emails_page'))
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        current_expiry = storage.get_web_user_email_expiry(web_id, email)
        if current_expiry:
            new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
            if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                flash('Email renewed successfully.', 'success')
                return redirect(url_for('emails_page'))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('emails_page'))
        current_expiry = expiry.get_user_email_expiry(uid, email)
        if current_expiry:
            new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
            if expiry.set_user_email_expiry(uid, email, new_expiry):
                flash('Email renewed successfully.', 'success')
                return redirect(url_for('emails_page'))
    flash('Could not renew email.', 'danger')
    return redirect(url_for('emails_page'))

@app.route('/emails/remove/<assignment_id>', methods=['POST'])
@admin_required
def remove_assignment(assignment_id):
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        flash('Invalid assignment.', 'danger')
        return redirect(url_for('emails_page'))
    if not _email_action_allowed(user_id, email):
        flash('You are not allowed to manage this email.', 'danger')
        return redirect(url_for('emails_page'))
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        if storage.remove_web_user_email(web_id, email):
            flash('Email removed.', 'success')
        else:
            flash('Could not remove email.', 'danger')
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('emails_page'))
        if expiry.remove_email_from_user(uid, email):
            flash('Email removed.', 'success')
        else:
            flash('Could not remove email.', 'danger')
    return redirect(url_for('emails_page'))

# ---------------------- Renewals (list expiring tomorrow for both) ----------------------
@app.route('/renewals')
@admin_required
def renewals_page():
    tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    current_user = get_web_user_by_id(session['user_id'])
    manageable_telegram, manageable_web = _manageable_scope()
    groups = []
    # Telegram users
    for uid in manageable_telegram:
        email_map = storage.get_all_telegram_user_email_assignments().get(uid, {})
        if isinstance(email_map, dict):
            expiring = [email for email, ed in email_map.items() if expiry.normalize_expiry_date(ed) == tomorrow_str]
            if expiring:
                identity = get_user_display_identity(uid)
                username = identity['username']
                full_name = identity['full_name']
                groups.append({
                    'user_id': uid,
                    'username': username,
                    'full_name': full_name,
                    'email_count': len(expiring),
                    'type': 'telegram'
                })
    # Web users
    for web_id in manageable_web:
        email_map = storage.get_web_user_email_assignments(web_id)
        if isinstance(email_map, dict):
            expiring = [email for email, ed in email_map.items() if expiry.normalize_expiry_date(ed) == tomorrow_str]
            if expiring:
                conn = get_db_connection()
                c = conn.cursor()
                c.execute('SELECT username, full_name FROM web_users WHERE id = ?', (web_id,))
                row = c.fetchone()
                conn.close()
                username = row[0] if row else f'web_{web_id}'
                full_name = row[1] if row else ''
                groups.append({
                    'user_id': f"web_{web_id}",
                    'username': username,
                    'full_name': full_name,
                    'email_count': len(expiring),
                    'type': 'web'
                })
    history = []
    return render_template('renewals.html', tomorrow=tomorrow_str, groups=groups, history=history)

# ---------------------- Search ----------------------
@app.route('/search')
@login_required
def search_page():
    categories = {
        'login_code': {'label': 'Login Code', 'icon': '🔑', 'permission': 'Login Code'},
        'reset': {'label': 'Reset Link', 'icon': '🔒', 'permission': 'Reset'},
        'household': {'label': 'Household', 'icon': '🏠', 'permission': 'Household'},
        'verify_email': {'label': 'Verify Email', 'icon': '✉️', 'permission': 'Verify Email'},
        'tv_login': {'label': 'TV Login', 'icon': '📺', 'permission': 'TV Login'},
        'verification_code': {'label': 'Verification Code', 'icon': '🔢', 'permission': 'Verification Code'},
        'verification_code_after_login': {'label': 'Verification Code After Login', 'icon': '🔐', 'permission': 'Verification Code After Login'},
    }
    user = get_web_user_by_id(session['user_id'])
    def has_perm(perm_key):
        if not user:
            return False
        if user['role'] in ('admin', 'super_admin'):
            return True
        perms = set(user.get('permissions', []))
        if user.get('telegram_id'):
            perms.update(permissions.get_user_permissions(user.get('telegram_id')))
        return perm_key in perms
    return render_template('search.html', categories=categories, has_perm=has_perm)

@app.route('/api/search', methods=['POST'])
@login_required
def api_search():
    data = request.get_json()
    category_key = data.get('category')
    emails_text = data.get('emails', '').strip()
    if not emails_text:
        return jsonify({'ok': False, 'error': 'No emails provided'}), 400
    email_list = utils.parse_emails(emails_text)
    if not email_list:
        return jsonify({'ok': False, 'error': 'No valid emails found'}), 400

    cat_map = {
        'login_code': 'Login Code',
        'reset': 'Reset',
        'household': 'Household',
        'verify_email': 'Verify Email',
        'tv_login': 'TV Login',
        'verification_code': 'Verification Code',
        'verification_code_after_login': 'Verification Code After Login'
    }
    category = cat_map.get(category_key)
    if not category:
        return jsonify({'ok': False, 'error': 'Invalid category'}), 400

    user = get_web_user_by_id(session['user_id'])
    telegram_id = normalize_telegram_id(user.get('telegram_id'))
    user_perms = set(user.get('permissions', []))
    if telegram_id:
        user_perms.update(permissions.get_user_permissions(telegram_id))

    if user.get('role') not in ('admin', 'super_admin') and category not in user_perms:
        return jsonify({'ok': False, 'error': f'You do not have permission for {category}'}), 403

    results = []
    for email in email_list:
        can_access = False
        if user.get('role') in ('admin', 'super_admin'):
            can_access = True
        elif storage.can_web_user_access_email(user['id'], email):
            can_access = True
        elif telegram_id and (permissions.can_user_access_email(telegram_id, email) or telegram_id == ADMIN_ID):
            can_access = True

        if not can_access:
            results.append({'email': email, 'status': 'denied', 'result': 'Not assigned to you', 'fetch_time': 0})
            continue

        content, fetch_time = email_fetcher.fetch_email_for_account(email, category)
        status = 'found' if 'Error:' not in content and 'No new' not in content and 'No relevant' not in content else 'not_found'

        if status == 'found':
            class WebAccessUser:
                def __init__(self, web_user):
                    self.id = web_user['id']
                    self.identity = {
                        'id': web_user['id'],
                        'type': 'web',
                        'username': web_user.get('username'),
                        'full_name': web_user.get('full_name'),
                        'telegram_id': normalize_telegram_id(web_user.get('telegram_id')),
                    }
            dummy_user = WebAccessUser(user)
            try:
                log_user_access(dummy_user, category, email, fetch_time, content)
            except Exception as e:
                logger.error(f"Web notification failed for {email}: {e}")

        items = []
        if status == 'found':
            if 'Login Code' in category:
                code = extractors.extract_login_code(content)
                if code != "No 4-digit code found.":
                    items.append(code)
            elif category == 'Verification Code':
                code = extractors.extract_verification_code(content)
                if code != "No 6-digit verification code found.":
                    items.append(code)
            elif category == 'Verification Code After Login':
                code = extractors.extract_verification_code_after_login('', content)
                if code:
                    items.append(code)
            elif 'Reset' in category:
                link = extractors.extract_reset_link(content)
                if link != "No reset link found.":
                    items.append(link)
            elif 'Household' in category:
                links = extractors.extract_household_links(content)
                if links != "No household links found.":
                    items = links.split('\n')
            elif 'Verify Email' in category:
                link = extractors.extract_verify_email_link(content)
                if link != "No verification link found.":
                    items.append(link)
            elif 'TV Login' in category:
                link = extractors.extract_tv_login_link(content)
                if link != "No TV login link found.":
                    items.append(link)

        results.append({
            'email': email,
            'status': status,
            'result': content,
            'fetch_time': fetch_time,
            'items': items
        })

    return jsonify({'ok': True, 'results': results})

# ---------------------- My Emails (fixed JSON serialization) ----------------------
@app.route('/my-emails')
@login_required
def my_emails_page():
    user = get_web_user_by_id(session['user_id'])
    telegram_id = normalize_telegram_id(user.get('telegram_id'))
    email_map = _combined_account_email_assignments(telegram_id=telegram_id, web_id=user['id'])
    emails = []
    today = expiry.today_ist()
    for email, expiry_date in email_map.items():
        norm_date = expiry.normalize_expiry_date(expiry_date)
        try:
            exp_date = expiry.parse_expiry_date(norm_date) if norm_date else None
            status = 'expired' if (exp_date and exp_date < today) else 'active'
        except Exception:
            status = 'active'
        emails.append({'email_norm': email, 'expiry_date': norm_date or expiry_date, 'status': status})
    emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')

    now = datetime.now(IST)
    month = request.args.get('month', now.strftime('%Y-%m'))
    try:
        y, m = map(int, month.split('-'))
        current_month = datetime(y, m, 1)
    except:
        current_month = now.replace(day=1)
    import calendar
    cal = calendar.Calendar(firstweekday=0)
    month_days = cal.monthdayscalendar(current_month.year, current_month.month)
    weeks = []
    for week in month_days:
        week_cells = []
        for day in week:
            if day == 0:
                # Out-of-month days – provide empty JSON-serializable values
                week_cells.append({
                    'date': None,
                    'date_str': '',
                    'in_month': False,
                    'is_today': False,
                    'emails': [],
                    'emails_json': []   # ensure JSON serializable
                })
            else:
                date_obj = current_month.replace(day=day)
                date_str = date_obj.strftime(DATE_FORMAT)
                day_emails = [e for e in emails if e['expiry_date'] == date_str]
                # Convert to plain dicts to avoid Undefined issues in JSON
                emails_json = [{'email': e['email_norm'], 'status': e['status']} for e in day_emails]
                week_cells.append({
                    'date': date_obj,
                    'date_str': date_str,
                    'in_month': True,
                    'is_today': date_str == now.strftime(DATE_FORMAT),
                    'emails': day_emails,
                    'emails_json': emails_json
                })
        weeks.append(week_cells)
    prev_month = (current_month - timedelta(days=1)).replace(day=1).strftime('%Y-%m')
    next_month = (current_month + timedelta(days=32)).replace(day=1).strftime('%Y-%m')
    month_count = len([e for e in emails if e['expiry_date'] and e['expiry_date'] >= now.strftime(DATE_FORMAT) and e['expiry_date'] <= (now + timedelta(days=30)).strftime(DATE_FORMAT)])
    return render_template('my_emails.html',
                           emails=emails,
                           today=now.strftime(DATE_FORMAT),
                           month_count=month_count,
                           current_month=current_month,
                           weeks=weeks,
                           prev_month=prev_month,
                           next_month=next_month)

# ---------------------- Admin Actions ----------------------
@app.route('/renew/user/<user_id>', methods=['POST'])
@admin_required
def renew_user_tomorrow(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
        email_map = storage.get_web_user_email_assignments(web_id)
        expiring = [email for email, ed in email_map.items() if expiry.normalize_expiry_date(ed) == tomorrow_str]
        renewed = 0
        for email in expiring:
            current_expiry = storage.get_web_user_email_expiry(web_id, email)
            if current_expiry:
                new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
                if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                    renewed += 1
        flash(f'Renewed {renewed} emails for web user.', 'success')
        return redirect(url_for('renewals_page'))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('renewals_page'))
        tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
        renewed, skipped = expiry.renew_emails_for_user_on_date(uid, tomorrow_str, admin_user_id=get_current_telegram_id())
        flash(f'Renewed {len(renewed)} emails. Skipped {len(skipped)}.', 'success')
        return redirect(url_for('renewals_page'))

@app.route('/logs')
@admin_required
def logs_page():
    with get_db_connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''
            SELECT id, user_id, category, email, fetch_time, message, created_at,
                   user_type, username, full_name, telegram_id
            FROM access_logs ORDER BY id DESC LIMIT 500
        ''').fetchall()
    searches = []
    events = []
    for row in rows:
        item = dict(row)
        item['user_type'] = item.get('user_type') or 'telegram'
        item['username'] = item.get('username') or ''
        item['full_name'] = item.get('full_name') or ''
        item['telegram_id'] = item.get('telegram_id')
        if not item['full_name'] and item['user_type'] == 'telegram':
            identity = get_user_display_identity(item['user_id'])
            item['full_name'] = identity['full_name']
            item['username'] = identity['username']
        item['display_name'] = item['full_name'] or item['username'] or f"ID {item['user_id']}"
        item['status'] = 'success'
        searches.append(item)
        events.append({
            'created_at': item['created_at'],
            'message': f"{item['display_name']} ({item['user_type']} ID: {item['user_id']}) accessed {item['email']}",
            'event_type': item['category'],
        })
    return render_template('logs.html', events=events, searches=searches)

@app.route('/settings')
@admin_required
def settings_page():
    settings = []
    return render_template('settings.html', settings=settings)

@app.route('/download-data')
@admin_required
def download_data():
    import io
    import zipfile
    from flask import send_file

    in_memory = io.BytesIO()
    with zipfile.ZipFile(in_memory, 'w', zipfile.ZIP_DEFLATED) as zf:
        path = SQLITE_DB_PATH
        if os.path.exists(path):
            with open(path, 'rb') as fh:
                zf.writestr(os.path.basename(path), fh.read())
    in_memory.seek(0)
    return send_file(in_memory, mimetype='application/zip', as_attachment=True, download_name='dashboard_data.zip')

# ---------------------- API Token management routes ----------------------
@app.route('/profile/generate-api-token', methods=['POST'])
@login_required
def generate_api_token():
    user = get_web_user_by_id(session['user_id'])
    if not user or (user['role'] != 'super_admin' and 'API Access' not in user.get('permissions', [])):
        flash('API Access permission is required to generate an API token.', 'danger')
        return redirect(url_for('profile'))
    token = storage.generate_web_api_token(user['id'])
    if token:
        flash('API token generated.', 'success')
    else:
        flash('Failed to generate token.', 'danger')
    return redirect(url_for('profile'))

@app.route('/profile/regenerate-api-token', methods=['POST'])
@login_required
def regenerate_api_token():
    user = get_web_user_by_id(session['user_id'])
    if not user or (user['role'] != 'super_admin' and 'API Access' not in user.get('permissions', [])):
        flash('API Access permission is required to regenerate an API token.', 'danger')
        return redirect(url_for('profile'))
    token = storage.generate_web_api_token(user['id'])
    if token:
        flash('API token regenerated.', 'success')
    else:
        flash('Failed to regenerate token.', 'danger')
    return redirect(url_for('profile'))

# ---------------------- Error Handlers ----------------------
@app.errorhandler(404)
def not_found(e):
    return render_template('error.html', code=404, title='Page Not Found', message='The requested page does not exist.'), 404

@app.errorhandler(500)
def server_error(e):
    return render_template('error.html', code=500, title='Server Error', message='An internal error occurred.'), 500

def start_bot_worker():
    worker = threading.Thread(
        target=lambda: run_telegram_bot(start_flask_api=False),
        name='telegram-bot-worker',
        daemon=True,
    )
    worker.start()
    logger.info('Telegram bot worker started in background.')
    return worker

if __name__ == '__main__':
    storage.init_sqlite_database()
    storage.load_approved_users()
    storage.load_sub_admin_users()
    storage.load_sub_admin_assignments()
    storage.load_user_email_assignments()
    storage.load_web_user_email_assignments()
    storage.load_renewal_decisions()
    storage.load_admin_expiry_permissions()
    start_bot_worker()
    port = int(os.environ.get('PORT') or os.environ.get('FLASK_PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)