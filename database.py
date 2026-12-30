import base64
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
import queue
import random
import re
import secrets
import shutil
import sqlite3
import ssl
import threading
import urllib.parse

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError, InvalidHashError

import document_service
import geocoding_service
import payment_service
import qr_service
import sms_service

try:
    import pg8000.dbapi as pg_dbapi
except ImportError:
    pg_dbapi = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, 'dailywork.db')
ENV_PATH = os.path.join(BASE_DIR, '.env')
DEFAULT_BACKUP_DIR = os.path.join(BASE_DIR, 'backups')

ALL_TABLES_EXPORT_ORDER = [
    'admins',
    'employers',
    'platform_admins',
    'workers',
    'jobs',
    'job_invitations',
    'applications',
    'attendance_qr_tokens',
    'attendance',
    'wages',
    'payments',
    'payment_webhook_events',
    'verification_documents',
    'messages',
    'reviews',
    'complaints',
    'complaint_evidence',
    'audit_logs',
    'notifications',
    'otps',
]

SERIAL_ID_TABLES = [
    'job_invitations',
    'applications',
    'attendance_qr_tokens',
    'attendance',
    'wages',
    'payments',
    'payment_webhook_events',
    'verification_documents',
    'messages',
    'reviews',
    'complaints',
    'complaint_evidence',
    'audit_logs',
    'notifications',
]


def get_sqlite_path() -> str:
    return os.environ.get('SQLITE_DB_PATH', DEFAULT_DB_PATH)


def normalize_mobile(mobile) -> str:
    """Normalizes Indian mobile numbers to canonical 10 digits to prevent duplicate accounts."""
    digits = ''.join(ch for ch in str(mobile or '') if ch.isdigit())
    if len(digits) == 12 and digits.startswith('91'):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]
    elif len(digits) > 10:
        digits = digits[-10:]
    return digits


def _load_env():
    if os.path.exists(ENV_PATH):
        try:
            with open(ENV_PATH, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#') or '=' not in line:
                        continue
                    key, val = line.split('=', 1)
                    key = key.strip()
                    val = val.strip().strip('"').strip("'")
                    if key and not os.environ.get(key):
                        os.environ[key] = val
        except Exception as e:
            print(f"Notice: Could not parse .env in database.py: {e}")


_load_env()


def get_database_url() -> str:
    """Returns normalized PostgreSQL URL if configured in environment, else empty string."""
    _load_env()
    db_url = os.environ.get('DATABASE_URL', '').strip()
    if db_url.startswith('postgres://'):
        db_url = 'postgresql://' + db_url[len('postgres://'):]
    return db_url


def is_postgres() -> bool:
    return bool(get_database_url()) and pg_dbapi is not None


def _normalize_row(cursor_desc, row):
    if row is None:
        return None
    if isinstance(row, dict):
        out = dict(row)
    else:
        cols = [
            col[0].decode('utf-8') if isinstance(col[0], bytes) else col[0]
            for col in (cursor_desc or [])
        ]
        out = dict(zip(cols, row))

    for k, v in out.items():
        if isinstance(v, datetime):
            out[k] = v.strftime('%Y-%m-%d %H:%M:%S')
    return out


class DBCursor:
    """Unified cursor adapter supporting SQLite (?) and PostgreSQL (%s) queries."""

    def __init__(self, raw_cursor, use_pg: bool):
        self._cursor = raw_cursor
        self._use_pg = use_pg

    @property
    def rowcount(self):
        return getattr(self._cursor, 'rowcount', -1)

    @property
    def lastrowid(self):
        return getattr(self._cursor, 'lastrowid', None)

    def execute(self, sql: str, params=None):
        adapted_sql = sql.replace('?', '%s') if self._use_pg else sql
        if params is not None:
            self._cursor.execute(adapted_sql, tuple(params))
        else:
            self._cursor.execute(adapted_sql)
        return self

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        if self._use_pg:
            return _normalize_row(self._cursor.description, row)
        return _normalize_row(None, dict(row))

    def fetchall(self):
        rows = self._cursor.fetchall()
        if self._use_pg:
            return [_normalize_row(self._cursor.description, r) for r in rows]
        return [_normalize_row(None, dict(r)) for r in rows]

    def close(self):
        self._cursor.close()


class _PgConnectionPool:
    """Thread-safe connection pool for pg8000 handling idle TLS disconnects cleanly."""

    def __init__(self, max_size: int = 10):
        self._max_size = max_size
        self._lock = threading.Lock()
        self._dsn = None
        self._pool = queue.LifoQueue(maxsize=max_size)

    def _create_raw_connection(self, db_url: str):
        parsed = urllib.parse.urlparse(db_url)
        query = urllib.parse.parse_qs(parsed.query)
        sslmode = (query.get('sslmode', [''])[0] or '').lower()

        host = parsed.hostname or 'localhost'
        port = parsed.port or 5432
        user = urllib.parse.unquote(parsed.username or '')
        password = urllib.parse.unquote(parsed.password or '')
        database = parsed.path.lstrip('/')

        if sslmode == 'disable' or ('.' not in host and not sslmode):
            ssl_context = None
        else:
            ssl_context = ssl.create_default_context()

        return pg_dbapi.connect(
            user=user,
            password=password,
            host=host,
            port=port,
            database=database,
            ssl_context=ssl_context,
            timeout=15
        )

    def _is_alive(self, raw_conn) -> bool:
        try:
            cur = raw_conn.cursor()
            cur.execute('SELECT 1')
            cur.fetchone()
            cur.close()
            raw_conn.commit()
            return True
        except Exception:
            return False

    def acquire(self, db_url: str):
        with self._lock:
            if self._dsn != db_url:
                self.close_all()
                self._dsn = db_url

        while True:
            try:
                raw_conn = self._pool.get_nowait()
            except queue.Empty:
                break
            if self._is_alive(raw_conn):
                return raw_conn
            try:
                raw_conn.close()
            except Exception:
                pass

        return self._create_raw_connection(db_url)

    def release(self, raw_conn, db_url: str, discard: bool = False):
        if discard or raw_conn is None:
            try:
                if raw_conn is not None:
                    raw_conn.close()
            except Exception:
                pass
            return

        with self._lock:
            if self._dsn != db_url:
                try:
                    raw_conn.close()
                except Exception:
                    pass
                return

        try:
            raw_conn.rollback()
            self._pool.put_nowait(raw_conn)
        except Exception:
            try:
                raw_conn.close()
            except Exception:
                pass

    def close_all(self):
        while True:
            try:
                raw_conn = self._pool.get_nowait()
                try:
                    raw_conn.close()
                except Exception:
                    pass
            except queue.Empty:
                break


_PG_POOL = _PgConnectionPool(max_size=10)


class DBConnection:
    """Unified connection adapter wrapping pooled PostgreSQL (pg8000) or WAL SQLite."""

    def __init__(self, raw_conn, use_pg: bool, pg_url: str = ''):
        self._conn = raw_conn
        self.use_pg = use_pg
        self._pg_url = pg_url
        self._closed = False
        self._dirty_error = False

    def cursor(self):
        return DBCursor(self._conn.cursor(), self.use_pg)

    def commit(self):
        try:
            self._conn.commit()
        except Exception:
            self._dirty_error = True
            raise

    def rollback(self):
        try:
            self._conn.rollback()
        except Exception:
            self._dirty_error = True

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self.use_pg:
            _PG_POOL.release(self._conn, self._pg_url, discard=self._dirty_error)
        else:
            self._conn.close()


def _connect_postgres(db_url: str):
    return _PG_POOL.acquire(db_url)


def get_db() -> DBConnection:
    db_url = get_database_url()
    if db_url:
        if pg_dbapi is None:
            raise RuntimeError(
                "DATABASE_URL is configured, but pg8000 is not installed. Run: pip install pg8000"
            )
        raw_conn = _PG_POOL.acquire(db_url)
        return DBConnection(raw_conn, use_pg=True, pg_url=db_url)

    sqlite_path = get_sqlite_path()
    parent_dir = os.path.dirname(os.path.abspath(sqlite_path))
    if parent_dir and not os.path.exists(parent_dir):
        os.makedirs(parent_dir, exist_ok=True)

    raw_conn = sqlite3.connect(sqlite_path, timeout=15)
    raw_conn.row_factory = sqlite3.Row
    raw_conn.execute('PRAGMA foreign_keys = ON')
    raw_conn.execute('PRAGMA busy_timeout = 15000')
    if sqlite_path != ':memory:':
        try:
            raw_conn.execute('PRAGMA journal_mode = WAL')
        except sqlite3.Error:
            pass
    return DBConnection(raw_conn, use_pg=False)


_NOTIFICATION_EVENT_CALLBACKS = []
_CHAT_EVENT_CALLBACKS = []


def register_notification_callback(fn):
    if fn not in _NOTIFICATION_EVENT_CALLBACKS:
        _NOTIFICATION_EVENT_CALLBACKS.append(fn)


def register_chat_callback(fn):
    if fn not in _CHAT_EVENT_CALLBACKS:
        _CHAT_EVENT_CALLBACKS.append(fn)


def _emit_post_commit_notifications(notifs: list):
    if not notifs:
        return
    for n in notifs:
        for cb in list(_NOTIFICATION_EVENT_CALLBACKS):
            try:
                cb(n)
            except Exception:
                pass


def _emit_post_commit_chat(events: list):
    if not events:
        return
    for ev in events:
        for cb in list(_CHAT_EVENT_CALLBACKS):
            try:
                cb(ev)
            except Exception:
                pass


@contextmanager
def db_transaction():
    """Atomic transaction context manager with guaranteed rollback & release on failure."""
    conn = get_db()
    conn._after_commit_notifs = []
    conn._after_commit_chat = []
    cursor = conn.cursor()
    committed_notifs = []
    committed_chat = []
    try:
        yield conn, cursor
        committed_notifs = list(getattr(conn, '_after_commit_notifs', []) or [])
        committed_chat = list(getattr(conn, '_after_commit_chat', []) or [])
        conn.commit()
    except Exception:
        conn._dirty_error = True
        conn.rollback()
        raise
    finally:
        try:
            cursor.close()
        except Exception:
            pass
        conn.close()
    _emit_post_commit_notifications(committed_notifs)
    _emit_post_commit_chat(committed_chat)


def get_db_info() -> dict:
    """Returns database engine type, migration version, and connection status."""
    db_url = get_database_url()
    using_pg = bool(db_url) and pg_dbapi is not None
    on_render = bool(os.environ.get('RENDER') or os.environ.get('RENDER_EXTERNAL_URL'))
    persistent = using_pg or not on_render
    schema_version = 0

    try:
        with db_transaction() as (conn, cursor):
            cursor.execute('SELECT 1 AS ok')
            cursor.fetchone()
            if _table_exists(conn, 'schema_migrations'):
                cursor.execute('SELECT COALESCE(MAX(version), 0) AS ver FROM schema_migrations')
                row = cursor.fetchone()
                schema_version = row['ver'] if row else 0
            connected = True
            err = None
    except Exception as e:
        connected = False
        err = re.sub(r'://[^@\s]+@', '://***@', str(e))

    return {
        'engine': 'PostgreSQL' if using_pg else 'SQLite',
        'connected': connected,
        'persistent': persistent,
        'on_render': on_render,
        'schema_version': schema_version,
        'warning': None if persistent else 'Running SQLite on Render without DATABASE_URL; data may reset on restart.',
        'error': err
    }


def _parse_json_list(value) -> list:
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


SECRET_FILE = os.path.join(BASE_DIR, '.app_secret')
_ARGON2_HASHER = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2, type=Type.ID)
_COMMON_PASSWORDS = {
    'password', 'password123', '12345678', '123456789', '1234567890',
    'qwerty123', 'admin123', 'labourlink', 'dailywork', 'welcome123'
}


def get_secret_key() -> str:
    """Returns server signing secret from env var, or generates/loads local random secret."""
    _load_env()
    env_key = os.environ.get('SECRET_KEY') or os.environ.get('FLASK_SECRET_KEY')
    if env_key and env_key.strip():
        return env_key.strip()
    if os.path.isfile(SECRET_FILE):
        try:
            with open(SECRET_FILE, 'r', encoding='utf-8') as f:
                val = f.read().strip()
                if val:
                    return val
        except Exception:
            pass
    generated = secrets.token_hex(32)
    try:
        with open(SECRET_FILE, 'w', encoding='utf-8') as f:
            f.write(generated)
    except Exception:
        pass
    os.environ['SECRET_KEY'] = generated
    return generated


def hash_password(password: str) -> str:
    """Hashes password securely with Argon2id."""
    return _ARGON2_HASHER.hash(str(password))


def verify_password(password: str, stored_hash: str) -> tuple[bool, bool]:
    """
    Verifies a plaintext password against a stored hash.
    Returns (is_valid, needs_upgrade_to_argon2id).
    """
    if not password or not stored_hash:
        return False, False
    if stored_hash.startswith('$argon2'):
        try:
            ok = _ARGON2_HASHER.verify(stored_hash, str(password))
            return ok, _ARGON2_HASHER.check_needs_rehash(stored_hash)
        except (VerifyMismatchError, InvalidHashError):
            return False, False
    # Legacy unsalted SHA-256 upgrade path for pre-existing migrated accounts only
    legacy_sha = hashlib.sha256(str(password).encode('utf-8')).hexdigest()
    if len(stored_hash) == 64 and hmac.compare_digest(legacy_sha, stored_hash):
        return True, True
    return False, False


def validate_password_strength(password: str) -> tuple[bool, str]:
    pwd = str(password or '')
    if len(pwd) < 8:
        return False, 'Password must be at least 8 characters long.'
    if len(pwd) > 128:
        return False, 'Password cannot exceed 128 characters.'
    if pwd.lower() in _COMMON_PASSWORDS:
        return False, 'Password is too common. Choose a stronger password.'
    if not any(ch.isalpha() for ch in pwd) or not any(ch.isdigit() for ch in pwd):
        return False, 'Password must contain both letters and numbers.'
    return True, ''


def mask_mobile(mobile: str) -> str:
    digits = normalize_mobile(mobile)
    if len(digits) < 4:
        return '******'
    return f"******{digits[-4:]}"


def mask_aadhar(aadhar: str) -> str:
    digits = ''.join(ch for ch in str(aadhar or '') if ch.isdigit())
    if not digits:
        return ''
    if len(digits) < 4:
        return 'XXXX-XXXX-XXXX'
    return f"XXXX-XXXX-{digits[-4:]}"


def sanitize_account(account: dict) -> dict:
    if not account:
        return None
    hidden = {'password_hash', 'failed_login_attempts', 'locked_until'}
    return {k: v for k, v in account.items() if k not in hidden}


def redact_worker_for_viewer(worker: dict, viewer_role: str, is_linked_to_viewer: bool = False, is_owner: bool = False) -> dict:
    """Applies strict PII protection depending on authenticated caller role and job relationship."""
    if not worker:
        return None
    w = dict(worker)
    masked_aadhar = mask_aadhar(w.pop('aadhar', '') or '')
    if masked_aadhar:
        w['aadhar_masked'] = masked_aadhar
    w['aadhar_provided'] = bool(masked_aadhar)

    if is_owner:
        return w

    if viewer_role == 'platform_admin':
        # Platform admins see full contact for verification/disputes, but never raw Aadhaar
        return w

    if viewer_role == 'employer':
        # Employers never get emergency contacts, Aadhaar numbers/masks, precise GPS, or admin suspension notes
        for private_field in (
            'emergency_contact', 'aadhar_masked', 'aadhar_provided',
            'latitude', 'longitude', 'location_updated_at',
            'gps_consent', 'sms_notifications_consent', 'whatsapp_notifications_consent',
            'suspended_reason', 'suspended_at', 'suspended_by'
        ):
            w.pop(private_field, None)
        if not is_linked_to_viewer:
            w['mobile'] = mask_mobile(w.get('mobile', ''))
            w['mobile_masked'] = True
            addr = str(w.get('address') or '')
            if ',' in addr:
                w['address'] = addr.split(',')[-1].strip()
            elif addr:
                w['address'] = 'Local Area'
        return w

    # Unauthenticated / unrelated viewers should never receive worker PII or coordinates
    return {
        'id': w.get('id'),
        'name': w.get('name'),
        'primary_category': w.get('primary_category'),
        'experience': w.get('experience'),
        'wage': w.get('wage'),
        'status': w.get('status'),
        'is_verified': bool(w.get('is_verified')),
        'rating_avg': round(float(w.get('rating_avg') or 0.0), 2),
        'total_ratings': int(w.get('total_ratings') or 0),
    }


# --- SCHEMA INSPECTORS & SAFE MIGRATIONS ---

def _table_exists(conn: DBConnection, table_name: str) -> bool:
    cur = conn.cursor()
    try:
        if conn.use_pg:
            cur.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = ?",
                (table_name,)
            )
        else:
            cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,)
            )
        return cur.fetchone() is not None
    finally:
        cur.close()


def _get_table_columns(conn: DBConnection, table_name: str) -> set:
    cur = conn.cursor()
    try:
        if conn.use_pg:
            cur.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = ?",
                (table_name,)
            )
            return {r['column_name'] for r in cur.fetchall()}
        cur.execute(f"PRAGMA table_info({table_name})")
        return {r['name'] for r in cur.fetchall()}
    finally:
        cur.close()


def _add_column_if_missing(conn: DBConnection, table_name: str, col_name: str, col_definition: str):
    existing = _get_table_columns(conn, table_name)
    if col_name not in existing:
        cur = conn.cursor()
        try:
            cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_definition}")
        finally:
            cur.close()


def _migration_v1_baseline(conn: DBConnection):
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS workers (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        mobile TEXT NOT NULL UNIQUE,
        age INTEGER,
        gender TEXT,
        address TEXT,
        pincode TEXT,
        aadhar TEXT,
        primary_category TEXT,
        skills TEXT,
        work_mode TEXT,
        wage TEXT,
        experience TEXT,
        last_employer TEXT,
        prev_location TEXT,
        work_desc TEXT,
        projects TEXT,
        education TEXT,
        certs TEXT,
        languages TEXT,
        available_days TEXT,
        start_time TEXT,
        end_time TEXT,
        travel TEXT,
        tools TEXT,
        emergency_contact TEXT,
        status TEXT DEFAULT 'Registered',
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS admins (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        mobile TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        company TEXT,
        gst TEXT,
        region TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY,
        admin_id TEXT,
        work_type TEXT NOT NULL,
        icon TEXT,
        worker_count INTEGER NOT NULL,
        skill_level TEXT,
        work_date TEXT NOT NULL,
        start_time TEXT NOT NULL,
        duration TEXT,
        daily_wage TEXT,
        job_desc TEXT,
        special_req TEXT,
        site_address TEXT NOT NULL,
        pincode TEXT,
        landmark TEXT,
        district TEXT,
        radius TEXT,
        status TEXT DEFAULT 'open',
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS applications (
        id {pk_auto},
        job_id TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        distance_km REAL,
        status TEXT DEFAULT 'Pending',
        applied_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(job_id, worker_id),
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE
    )
    ''')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS notifications (
        id {pk_auto},
        recipient_type TEXT NOT NULL,
        recipient_id TEXT,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        notif_type TEXT,
        is_read INTEGER DEFAULT 0,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS otps (
        mobile TEXT PRIMARY KEY,
        otp TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')
    cur.close()


def _migration_v2_additive_columns(conn: DBConnection):
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'workers', 'is_verified', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'workers', 'rating_avg', 'REAL DEFAULT 0.0')
    _add_column_if_missing(conn, 'workers', 'total_ratings', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'workers', 'updated_at', ts_type)

    _add_column_if_missing(conn, 'admins', 'is_active', 'INTEGER DEFAULT 1')
    _add_column_if_missing(conn, 'admins', 'updated_at', ts_type)

    _add_column_if_missing(conn, 'jobs', 'admin_id', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'employer_id', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'job_desc', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'updated_at', ts_type)

    _add_column_if_missing(conn, 'applications', 'distance_km', 'REAL')
    _add_column_if_missing(conn, 'applications', 'reviewed_at', 'TEXT')
    _add_column_if_missing(conn, 'applications', 'notes', 'TEXT')

    _add_column_if_missing(conn, 'notifications', 'notif_type', 'TEXT')

    _add_column_if_missing(conn, 'otps', 'attempts', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'otps', 'purpose', "TEXT DEFAULT 'auth'")


def _migration_v3_expanded_tables_and_indexes(conn: DBConnection):
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    # Employers table (mirrors and extends employer/contractor profiles)
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS employers (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        mobile TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        company TEXT,
        gst TEXT,
        region TEXT,
        is_verified INTEGER DEFAULT 0,
        rating_avg REAL DEFAULT 0.0,
        total_ratings INTEGER DEFAULT 0,
        is_active INTEGER DEFAULT 1,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        updated_at {ts_type}
    )
    ''')

    # Separate Platform Administrators table
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS platform_admins (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        email TEXT UNIQUE,
        mobile TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT DEFAULT 'super_admin',
        is_active INTEGER DEFAULT 1,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    # Private Messages
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS messages (
        id {pk_auto},
        sender_type TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        receiver_type TEXT NOT NULL,
        receiver_id TEXT NOT NULL,
        job_id TEXT,
        body TEXT NOT NULL,
        is_read INTEGER DEFAULT 0,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL
    )
    ''')

    # Worker Attendance
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS attendance (
        id {pk_auto},
        job_id TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        work_date TEXT NOT NULL,
        check_in_at TEXT,
        check_out_at TEXT,
        status TEXT DEFAULT 'Scheduled',
        marked_by TEXT,
        notes TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(job_id, worker_id, work_date),
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE
    )
    ''')

    # Wage Records
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS wages (
        id {pk_auto},
        job_id TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        employer_id TEXT,
        work_date TEXT NOT NULL,
        agreed_amount REAL NOT NULL,
        bonus_amount REAL DEFAULT 0.0,
        deduction_amount REAL DEFAULT 0.0,
        net_amount REAL NOT NULL,
        status TEXT DEFAULT 'Pending',
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(job_id, worker_id, work_date),
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE,
        FOREIGN KEY(employer_id) REFERENCES employers(id) ON DELETE SET NULL
    )
    ''')

    # Payments
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS payments (
        id {pk_auto},
        wage_id INTEGER,
        job_id TEXT,
        worker_id TEXT NOT NULL,
        employer_id TEXT,
        amount REAL NOT NULL,
        payment_method TEXT DEFAULT 'Cash/UPI',
        transaction_ref TEXT,
        status TEXT DEFAULT 'Pending',
        paid_at TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(wage_id) REFERENCES wages(id) ON DELETE SET NULL,
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL,
        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE,
        FOREIGN KEY(employer_id) REFERENCES employers(id) ON DELETE SET NULL
    )
    ''')

    # Ratings & Reviews
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS reviews (
        id {pk_auto},
        job_id TEXT,
        reviewer_type TEXT NOT NULL,
        reviewer_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        rating INTEGER NOT NULL CHECK(rating >= 1 AND rating <= 5),
        comment TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(job_id, reviewer_type, reviewer_id, target_type, target_id),
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL
    )
    ''')

    # Complaints
    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS complaints (
        id {pk_auto},
        complainant_type TEXT NOT NULL,
        complainant_id TEXT NOT NULL,
        against_type TEXT,
        against_id TEXT,
        job_id TEXT,
        category TEXT NOT NULL,
        description TEXT NOT NULL,
        status TEXT DEFAULT 'Open',
        resolution_notes TEXT,
        resolved_by TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        resolved_at TEXT,
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE SET NULL
    )
    ''')

    # Production Indexes
    indexes = [
        'CREATE INDEX IF NOT EXISTS idx_workers_mobile ON workers(mobile)',
        'CREATE INDEX IF NOT EXISTS idx_workers_trade_status ON workers(primary_category, status)',
        'CREATE INDEX IF NOT EXISTS idx_employers_mobile ON employers(mobile)',
        'CREATE INDEX IF NOT EXISTS idx_employers_region ON employers(region)',
        'CREATE INDEX IF NOT EXISTS idx_jobs_status_date ON jobs(status, work_date)',
        'CREATE INDEX IF NOT EXISTS idx_jobs_employer ON jobs(employer_id)',
        'CREATE INDEX IF NOT EXISTS idx_jobs_admin ON jobs(admin_id)',
        'CREATE INDEX IF NOT EXISTS idx_apps_job ON applications(job_id, status)',
        'CREATE INDEX IF NOT EXISTS idx_apps_worker ON applications(worker_id, status)',
        'CREATE INDEX IF NOT EXISTS idx_notif_recipient ON notifications(recipient_type, id)',
        'CREATE INDEX IF NOT EXISTS idx_msg_receiver ON messages(receiver_type, receiver_id, created_at)',
        'CREATE INDEX IF NOT EXISTS idx_att_worker_date ON attendance(worker_id, work_date)',
        'CREATE INDEX IF NOT EXISTS idx_wages_worker_status ON wages(worker_id, status)',
        'CREATE INDEX IF NOT EXISTS idx_pay_worker_status ON payments(worker_id, status)',
        'CREATE INDEX IF NOT EXISTS idx_reviews_target ON reviews(target_type, target_id)',
        'CREATE INDEX IF NOT EXISTS idx_complaints_status ON complaints(status, created_at)',
    ]
    for idx_sql in indexes:
        cur.execute(idx_sql)
    cur.close()


def _migration_v4_backfill_employers(conn: DBConnection):
    """Preserves all existing employer accounts from admins into employers without data loss."""
    cur = conn.cursor()
    cur.execute('SELECT id, name, mobile, password_hash, company, gst, region, created_at FROM admins')
    existing_admins = cur.fetchall()
    for adm in existing_admins:
        clean_mobile = normalize_mobile(adm['mobile'])
        cur.execute('''
        INSERT INTO employers (id, name, mobile, password_hash, company, gst, region, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (mobile) DO NOTHING
        ''', (
            adm['id'], adm['name'], clean_mobile, adm['password_hash'],
            adm.get('company'), adm.get('gst'), adm.get('region'), adm.get('created_at')
        ))

    job_cols = _get_table_columns(conn, 'jobs')
    if 'admin_mobile' in job_cols:
        cur.execute('SELECT id, admin_mobile FROM jobs WHERE employer_id IS NULL AND admin_mobile IS NOT NULL')
        for j in cur.fetchall():
            clean_m = normalize_mobile(j['admin_mobile'])
            cur.execute('SELECT id FROM employers WHERE mobile = ?', (clean_m,))
            emp = cur.fetchone()
            if emp:
                cur.execute(
                    'UPDATE jobs SET employer_id = ?, admin_id = COALESCE(admin_id, ?) WHERE id = ?',
                    (emp['id'], emp['id'], j['id'])
                )

    cur.execute('''
    UPDATE jobs SET employer_id = admin_id
    WHERE employer_id IS NULL AND admin_id IS NOT NULL
      AND EXISTS (SELECT 1 FROM employers e WHERE e.id = jobs.admin_id)
    ''')
    cur.close()


def _migration_v5_security_auth_and_privacy(conn: DBConnection):
    """Adds server-managed sessions, rate limiting, account lockouts, OTP hashes, and phone verification flags."""
    cur = conn.cursor()
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'workers', 'phone_verified', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'workers', 'phone_verified_at', 'TEXT')

    for tbl in ('admins', 'employers', 'platform_admins'):
        if _table_exists(conn, tbl):
            _add_column_if_missing(conn, tbl, 'phone_verified', 'INTEGER DEFAULT 0')
            _add_column_if_missing(conn, tbl, 'phone_verified_at', 'TEXT')
            _add_column_if_missing(conn, tbl, 'failed_login_attempts', 'INTEGER DEFAULT 0')
            _add_column_if_missing(conn, tbl, 'locked_until', 'TEXT')
            _add_column_if_missing(conn, tbl, 'password_updated_at', 'TEXT')

    _add_column_if_missing(conn, 'otps', 'otp_hash', 'TEXT')
    _add_column_if_missing(conn, 'otps', 'max_attempts', 'INTEGER DEFAULT 5')
    _add_column_if_missing(conn, 'otps', 'locked_until', 'TEXT')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS auth_sessions (
        token_hash TEXT PRIMARY KEY,
        role TEXT NOT NULL,
        user_id TEXT NOT NULL,
        mobile TEXT,
        csrf_token TEXT NOT NULL,
        ip_address TEXT,
        user_agent TEXT,
        expires_at TEXT NOT NULL,
        revoked INTEGER DEFAULT 0,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        last_seen_at TEXT
    )
    ''')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS rate_limits (
        bucket_key TEXT PRIMARY KEY,
        attempts INTEGER NOT NULL DEFAULT 0,
        window_start TEXT NOT NULL,
        locked_until TEXT
    )
    ''')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_sessions_user ON auth_sessions(role, user_id, revoked)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_sessions_exp ON auth_sessions(expires_at)')
    cur.close()


def _migration_v6_employment_marketplace(conn: DBConnection):
    """Adds full employment marketplace columns to workers, jobs, and applications safely."""
    cur = conn.cursor()

    _add_column_if_missing(conn, 'workers', 'availability_status', "TEXT DEFAULT 'Available'")

    _add_column_if_missing(conn, 'jobs', 'job_title', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'required_skills', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'working_hours', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'completed_at', 'TEXT')

    _add_column_if_missing(conn, 'applications', 'withdrawn_at', 'TEXT')
    _add_column_if_missing(conn, 'applications', 'completed_at', 'TEXT')
    _add_column_if_missing(conn, 'applications', 'employer_note', 'TEXT')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_jobs_district_status ON jobs(district, status)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_apps_status ON applications(job_id, status)')
    cur.close()


def _migration_v7_location_and_notifications(conn: DBConnection):
    """Adds geolocation coordinates, notification consents, invitations, and notification deduplication/retry tracking."""
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'workers', 'latitude', 'REAL')
    _add_column_if_missing(conn, 'workers', 'longitude', 'REAL')
    _add_column_if_missing(conn, 'workers', 'location_updated_at', 'TEXT')
    _add_column_if_missing(conn, 'workers', 'preferred_radius_km', 'INTEGER DEFAULT 10')
    _add_column_if_missing(conn, 'workers', 'gps_consent', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'workers', 'sms_notifications_consent', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'workers', 'whatsapp_notifications_consent', 'INTEGER DEFAULT 0')

    for tbl in ('employers', 'admins'):
        if _table_exists(conn, tbl):
            _add_column_if_missing(conn, tbl, 'sms_notifications_consent', 'INTEGER DEFAULT 0')
            _add_column_if_missing(conn, tbl, 'whatsapp_notifications_consent', 'INTEGER DEFAULT 0')

    _add_column_if_missing(conn, 'jobs', 'latitude', 'REAL')
    _add_column_if_missing(conn, 'jobs', 'longitude', 'REAL')
    _add_column_if_missing(conn, 'jobs', 'geocoded_source', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'radius_km', 'REAL DEFAULT 10.0')
    _add_column_if_missing(conn, 'jobs', 'schedule_reminder_sent', 'INTEGER DEFAULT 0')

    _add_column_if_missing(conn, 'notifications', 'job_id', 'TEXT')
    _add_column_if_missing(conn, 'notifications', 'related_type', 'TEXT')
    _add_column_if_missing(conn, 'notifications', 'related_id', 'TEXT')
    _add_column_if_missing(conn, 'notifications', 'dedup_key', 'TEXT')
    _add_column_if_missing(conn, 'notifications', 'read_at', 'TEXT')
    _add_column_if_missing(conn, 'notifications', 'delivery_channel', "TEXT DEFAULT 'in_app'")
    _add_column_if_missing(conn, 'notifications', 'delivery_status', "TEXT DEFAULT 'delivered'")
    _add_column_if_missing(conn, 'notifications', 'retry_count', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'notifications', 'last_error', 'TEXT')
    _add_column_if_missing(conn, 'notifications', 'next_retry_at', 'TEXT')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS job_invitations (
        id {pk_auto},
        job_id TEXT NOT NULL,
        employer_id TEXT NOT NULL,
        worker_id TEXT NOT NULL,
        message TEXT,
        status TEXT DEFAULT 'Pending',
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        responded_at TEXT,
        UNIQUE(job_id, worker_id),
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE,
        FOREIGN KEY(worker_id) REFERENCES workers(id) ON DELETE CASCADE
    )
    ''')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_workers_geo ON workers(latitude, longitude)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_jobs_geo ON jobs(latitude, longitude, status)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(recipient_type, recipient_id, is_read, id)')
    cur.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_notif_dedup ON notifications(recipient_type, recipient_id, dedup_key) WHERE dedup_key IS NOT NULL')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_invites_worker ON job_invitations(worker_id, status)')
    cur.close()


def _migration_v8_chat_and_attendance(conn: DBConnection):
    """Upgrades messages (read_at receipts & thread indexes) and digital attendance (QR tokens, check-in/out, location check, approvals)."""
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'messages', 'read_at', 'TEXT')

    _add_column_if_missing(conn, 'attendance', 'check_in_method', "TEXT DEFAULT 'manual'")
    _add_column_if_missing(conn, 'attendance', 'check_out_method', 'TEXT')
    _add_column_if_missing(conn, 'attendance', 'check_in_lat', 'REAL')
    _add_column_if_missing(conn, 'attendance', 'check_in_lng', 'REAL')
    _add_column_if_missing(conn, 'attendance', 'check_in_distance_km', 'REAL')
    _add_column_if_missing(conn, 'attendance', 'check_in_location_verified', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'attendance', 'check_out_lat', 'REAL')
    _add_column_if_missing(conn, 'attendance', 'check_out_lng', 'REAL')
    _add_column_if_missing(conn, 'attendance', 'check_out_distance_km', 'REAL')
    _add_column_if_missing(conn, 'attendance', 'check_out_location_verified', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'attendance', 'hours_worked', 'REAL DEFAULT 0.0')
    _add_column_if_missing(conn, 'attendance', 'approval_status', "TEXT DEFAULT 'Pending'")
    _add_column_if_missing(conn, 'attendance', 'approved_by', 'TEXT')
    _add_column_if_missing(conn, 'attendance', 'approved_at', 'TEXT')
    _add_column_if_missing(conn, 'attendance', 'approval_notes', 'TEXT')
    _add_column_if_missing(conn, 'attendance', 'qr_token_id', 'INTEGER')
    _add_column_if_missing(conn, 'attendance', 'updated_at', 'TEXT')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS attendance_qr_tokens (
        id {pk_auto},
        job_id TEXT NOT NULL,
        employer_id TEXT NOT NULL,
        work_date TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        short_code TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        is_active INTEGER DEFAULT 1,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(job_id) REFERENCES jobs(id) ON DELETE CASCADE
    )
    ''')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_msg_participants ON messages(sender_type, sender_id, receiver_type, receiver_id, id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_msg_job ON messages(job_id, id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_att_job_date ON attendance(job_id, work_date, approval_status)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_qr_job_date ON attendance_qr_tokens(job_id, work_date, is_active)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_qr_short_code ON attendance_qr_tokens(short_code, is_active)')
    cur.close()


def _migration_v9_wages_and_payments(conn: DBConnection):
    """Adds daily wage rate/days tracking, completion/approval fields, gateway verification columns, and duplicate-payment guards."""
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'applications', 'agreed_daily_wage', 'REAL')

    _add_column_if_missing(conn, 'wages', 'daily_wage', 'REAL')
    _add_column_if_missing(conn, 'wages', 'days_worked', 'REAL DEFAULT 1.0')
    _add_column_if_missing(conn, 'wages', 'work_completed', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'wages', 'approval_status', "TEXT DEFAULT 'Pending'")
    _add_column_if_missing(conn, 'wages', 'approved_by', 'TEXT')
    _add_column_if_missing(conn, 'wages', 'approved_at', 'TEXT')
    _add_column_if_missing(conn, 'wages', 'notes', 'TEXT')
    _add_column_if_missing(conn, 'wages', 'updated_at', 'TEXT')

    cur.execute('UPDATE wages SET daily_wage = agreed_amount WHERE daily_wage IS NULL AND agreed_amount IS NOT NULL')
    cur.execute('UPDATE wages SET days_worked = 1.0 WHERE days_worked IS NULL OR days_worked <= 0')

    _add_column_if_missing(conn, 'payments', 'gateway_provider', "TEXT DEFAULT 'razorpay'")
    _add_column_if_missing(conn, 'payments', 'gateway_order_id', 'TEXT')
    _add_column_if_missing(conn, 'payments', 'gateway_payment_id', 'TEXT')
    _add_column_if_missing(conn, 'payments', 'gateway_signature', 'TEXT')
    _add_column_if_missing(conn, 'payments', 'currency', "TEXT DEFAULT 'INR'")
    _add_column_if_missing(conn, 'payments', 'failure_reason', 'TEXT')
    _add_column_if_missing(conn, 'payments', 'initiated_by', 'TEXT')
    _add_column_if_missing(conn, 'payments', 'verified_at', 'TEXT')
    _add_column_if_missing(conn, 'payments', 'updated_at', 'TEXT')

    cur.execute(f'''
    CREATE TABLE IF NOT EXISTS payment_webhook_events (
        id {pk_auto},
        gateway_provider TEXT NOT NULL,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT,
        gateway_order_id TEXT,
        gateway_payment_id TEXT,
        payload_hash TEXT,
        signature_valid INTEGER DEFAULT 0,
        processed_at TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    ''')

    cur.execute('CREATE INDEX IF NOT EXISTS idx_wages_employer_status ON wages(employer_id, status, approval_status)')
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pay_tx_ref ON payments(transaction_ref) WHERE transaction_ref IS NOT NULL AND transaction_ref != ''")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pay_gw_order ON payments(gateway_order_id) WHERE gateway_order_id IS NOT NULL AND gateway_order_id != ''")
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_pay_unique_active_wage ON payments(wage_id) WHERE wage_id IS NOT NULL AND status IN ('Pending', 'Processing', 'Paid', 'Completed')")
    cur.close()


def _migration_v10_reviews_and_verifications(conn: DBConnection):
    """Adds review moderation metadata, duplicate-review uniqueness index, and verification_documents storage metadata."""
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'reviews', 'is_hidden', 'INTEGER DEFAULT 0')
    _add_column_if_missing(conn, 'reviews', 'moderation_status', "TEXT DEFAULT 'Visible'")
    _add_column_if_missing(conn, 'reviews', 'moderation_reason', 'TEXT')
    _add_column_if_missing(conn, 'reviews', 'moderated_by', 'TEXT')
    _add_column_if_missing(conn, 'reviews', 'moderated_at', 'TEXT')
    _add_column_if_missing(conn, 'reviews', 'updated_at', 'TEXT')

    cur.execute('''
    CREATE TABLE IF NOT EXISTS verification_documents (
        id {pk_auto},
        owner_type TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        doc_category TEXT NOT NULL,
        doc_type TEXT NOT NULL,
        doc_number_masked TEXT,
        doc_number_hash TEXT,
        original_filename TEXT NOT NULL,
        stored_filename TEXT NOT NULL UNIQUE,
        mime_type TEXT NOT NULL,
        file_size_bytes INTEGER NOT NULL,
        file_sha256 TEXT NOT NULL,
        status TEXT DEFAULT 'Pending',
        rejection_reason TEXT,
        reviewed_by TEXT,
        reviewed_at TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        updated_at {ts_type}
    )
    '''.format(pk_auto=pk_auto, ts_type=ts_type))

    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_reviews_unique_job ON reviews(job_id, reviewer_type, reviewer_id, target_type, target_id) WHERE job_id IS NOT NULL")
    cur.execute('CREATE INDEX IF NOT EXISTS idx_reviews_visible_target ON reviews(target_type, target_id, is_hidden)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_verif_owner ON verification_documents(owner_type, owner_id, status)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_verif_status ON verification_documents(status, created_at)')
    cur.close()


def _migration_v11_complaints_and_admin_moderation(conn: DBConnection):
    """Adds Stage 4 complaint codes, evidence storage, account/job suspension metadata, and admin audit_logs."""
    cur = conn.cursor()
    pk_auto = 'SERIAL PRIMARY KEY' if conn.use_pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
    ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'

    _add_column_if_missing(conn, 'complaints', 'complaint_code', 'TEXT')
    _add_column_if_missing(conn, 'complaints', 'related_type', 'TEXT')
    _add_column_if_missing(conn, 'complaints', 'related_id', 'TEXT')
    _add_column_if_missing(conn, 'complaints', 'payment_id', 'INTEGER')
    _add_column_if_missing(conn, 'complaints', 'wage_id', 'INTEGER')
    _add_column_if_missing(conn, 'complaints', 'updated_at', 'TEXT')

    # Backfill unique complaint_code for any pre-existing complaints without modifying their status or data
    cur.execute("SELECT id FROM complaints WHERE complaint_code IS NULL OR complaint_code = ''")
    for row in cur.fetchall():
        cid = int(row['id'])
        cur.execute("UPDATE complaints SET complaint_code = ? WHERE id = ?", (f"CMP-{100000 + cid}", cid))

    cur.execute('''
    CREATE TABLE IF NOT EXISTS complaint_evidence (
        id {pk_auto},
        complaint_id INTEGER NOT NULL,
        uploader_type TEXT NOT NULL,
        uploader_id TEXT NOT NULL,
        original_filename TEXT NOT NULL,
        stored_filename TEXT NOT NULL UNIQUE,
        mime_type TEXT NOT NULL,
        file_size_bytes INTEGER NOT NULL,
        file_sha256 TEXT NOT NULL,
        caption TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(complaint_id) REFERENCES complaints(id) ON DELETE CASCADE
    )
    '''.format(pk_auto=pk_auto, ts_type=ts_type))

    cur.execute('''
    CREATE TABLE IF NOT EXISTS audit_logs (
        id {pk_auto},
        actor_role TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        actor_name TEXT,
        action TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        reason TEXT,
        details_json TEXT,
        ip_address TEXT,
        created_at {ts_type} DEFAULT CURRENT_TIMESTAMP
    )
    '''.format(pk_auto=pk_auto, ts_type=ts_type))

    _add_column_if_missing(conn, 'workers', 'is_active', 'INTEGER DEFAULT 1')
    _add_column_if_missing(conn, 'workers', 'suspended_reason', 'TEXT')
    _add_column_if_missing(conn, 'workers', 'suspended_at', 'TEXT')
    _add_column_if_missing(conn, 'workers', 'suspended_by', 'TEXT')

    _add_column_if_missing(conn, 'employers', 'suspended_reason', 'TEXT')
    _add_column_if_missing(conn, 'employers', 'suspended_at', 'TEXT')
    _add_column_if_missing(conn, 'employers', 'suspended_by', 'TEXT')

    _add_column_if_missing(conn, 'admins', 'suspended_reason', 'TEXT')
    _add_column_if_missing(conn, 'admins', 'suspended_at', 'TEXT')
    _add_column_if_missing(conn, 'admins', 'suspended_by', 'TEXT')

    _add_column_if_missing(conn, 'jobs', 'moderation_reason', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'moderated_by', 'TEXT')
    _add_column_if_missing(conn, 'jobs', 'moderated_at', 'TEXT')

    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_complaints_code ON complaints(complaint_code) WHERE complaint_code IS NOT NULL AND complaint_code != ''")
    cur.execute('CREATE INDEX IF NOT EXISTS idx_complaints_complainant ON complaints(complainant_type, complainant_id, created_at)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_complaints_job ON complaints(job_id)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_complaint_evidence_cmp ON complaint_evidence(complaint_id, created_at)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at, action)')
    cur.execute('CREATE INDEX IF NOT EXISTS idx_audit_logs_target ON audit_logs(target_type, target_id)')
    cur.close()


MIGRATIONS = [
    (1, 'baseline_core_tables', _migration_v1_baseline),
    (2, 'additive_core_columns', _migration_v2_additive_columns),
    (3, 'expanded_domain_tables_and_indexes', _migration_v3_expanded_tables_and_indexes),
    (4, 'backfill_employers_and_job_links', _migration_v4_backfill_employers),
    (5, 'security_sessions_rate_limits', _migration_v5_security_auth_and_privacy),
    (6, 'employment_marketplace_fields', _migration_v6_employment_marketplace),
    (7, 'location_matching_and_realtime_notifications', _migration_v7_location_and_notifications),
    (8, 'private_chat_and_digital_attendance', _migration_v8_chat_and_attendance),
    (9, 'wages_and_payment_gateway', _migration_v9_wages_and_payments),
    (10, 'reviews_and_document_verification', _migration_v10_reviews_and_verifications),
    (11, 'complaints_and_admin_moderation', _migration_v11_complaints_and_admin_moderation),
]


def run_migrations():
    with db_transaction() as (conn, cur):
        ts_type = 'TIMESTAMP' if conn.use_pg else 'DATETIME'
        cur.execute(f'''
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            applied_at {ts_type} DEFAULT CURRENT_TIMESTAMP
        )
        ''')
        cur.execute('SELECT version FROM schema_migrations')
        applied = {r['version'] for r in cur.fetchall()}

        for version, name, fn in MIGRATIONS:
            if version not in applied:
                fn(conn)
                cur.execute(
                    'INSERT INTO schema_migrations (version, name) VALUES (?, ?) ON CONFLICT (version) DO NOTHING',
                    (version, name)
                )


def init_db():
    """Initializes database schema and migrations cleanly with zero demo or seeded data."""
    run_migrations()


# --- NOTIFICATION & GEO HELPERS ---

def _insert_notification(
    conn, cursor, recipient_type: str, recipient_id: str, title: str, message: str,
    notif_type: str = 'system', job_id: str = None, related_type: str = None, related_id: str = None,
    dedup_key: str = None, delivery_channel: str = 'in_app', delivery_status: str = 'delivered',
    retry_count: int = 0, last_error: str = None
):
    r_type = 'admin' if recipient_type == 'employer' else recipient_type
    r_id = str(recipient_id or 'all')
    if dedup_key:
        cursor.execute(
            'SELECT * FROM notifications WHERE recipient_type = ? AND recipient_id = ? AND dedup_key = ?',
            (r_type, r_id, dedup_key)
        )
        existing = cursor.fetchone()
        if existing:
            return existing

    rel_id_str = str(related_id) if related_id is not None else None
    params = (
        r_type, r_id, title, message, notif_type,
        job_id, related_type, rel_id_str,
        dedup_key, delivery_channel, delivery_status, retry_count, last_error
    )
    if conn.use_pg:
        cursor.execute('''
        INSERT INTO notifications (
            recipient_type, recipient_id, title, message, notif_type,
            job_id, related_type, related_id, dedup_key,
            delivery_channel, delivery_status, retry_count, last_error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING *
        ''', params)
        notif = cursor.fetchone()
    else:
        cursor.execute('''
        INSERT INTO notifications (
            recipient_type, recipient_id, title, message, notif_type,
            job_id, related_type, related_id, dedup_key,
            delivery_channel, delivery_status, retry_count, last_error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', params)
        new_id = cursor.lastrowid
        cursor.execute('SELECT * FROM notifications WHERE id = ?', (new_id,))
        notif = cursor.fetchone()

    if notif and hasattr(conn, '_after_commit_notifs'):
        conn._after_commit_notifs.append(notif)
    return notif


def _resolve_coordinates(data: dict, address: str = '', pincode: str = '', district: str = '', landmark: str = ''):
    lat = data.get('latitude')
    lng = data.get('longitude')
    if geocoding_service.is_valid_coordinates(lat, lng):
        src = str(data.get('geocoded_source') or ('gps' if data.get('gps_consent') else 'coordinates')).strip()
        return round(float(lat), 6), round(float(lng), 6), src
    geo = geocoding_service.geocode_location(
        address=address or '',
        pincode=pincode or '',
        district=district or '',
        landmark=landmark or ''
    )
    if geo.get('found'):
        return geo['latitude'], geo['longitude'], geo.get('provider', 'geocoded')
    return None, None, 'unresolved'


def _skill_tokens(raw) -> set:
    if isinstance(raw, list):
        items = raw
    else:
        items = _parse_json_list(raw) or ([s.strip() for s in str(raw or '').split(',') if s.strip()])
    tokens = set()
    for item in items:
        clean = re.sub(r'[^\w\s&/+]', '', str(item or '').lower()).strip()
        if clean:
            tokens.add(clean)
            for part in re.split(r'[\s,&/]+', clean):
                if len(part) >= 3:
                    tokens.add(part)
    return tokens


def _skills_overlap(job_work_type: str, job_skills: list, worker_cat: str, worker_skills: list) -> bool:
    w_tokens = _skill_tokens([worker_cat or ''] + (worker_skills or []))
    if not w_tokens:
        return True
    j_tokens = _skill_tokens([job_work_type or ''] + (job_skills or []))
    if not j_tokens:
        return True
    return bool(w_tokens & j_tokens)


# --- WORKER OPERATIONS ---

def _hydrate_worker(item: dict) -> dict:
    if item is None:
        return None
    item['skills'] = _parse_json_list(item.get('skills'))
    item['languages'] = _parse_json_list(item.get('languages'))
    item['available_days'] = _parse_json_list(item.get('available_days'))
    item['is_active'] = 1 if item.get('is_active') is None else int(item.get('is_active'))
    return item


def create_worker(data: dict):
    with db_transaction() as (conn, cursor):
        mobile = normalize_mobile(data.get('mobile', ''))
        cursor.execute('SELECT id, phone_verified, latitude, longitude, gps_consent FROM workers WHERE mobile = ?', (mobile,))
        existing = cursor.fetchone()
        is_new_worker = existing is None

        worker_id = (existing['id'] if existing else None) or data.get('id') or f"DW-{secrets.randbelow(900000) + 100000}"
        skills_json = json.dumps(data.get('skills', [])) if isinstance(data.get('skills'), list) else (data.get('skills') or '[]')
        languages_json = json.dumps(data.get('languages', [])) if isinstance(data.get('languages'), list) else (data.get('languages') or '[]')
        days_json = json.dumps(data.get('available_days', [])) if isinstance(data.get('available_days'), list) else (data.get('available_days') or '[]')
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        masked_aadhar = mask_aadhar(data.get('aadhar', ''))
        phone_verified = 1 if (data.get('phone_verified') or (existing and existing.get('phone_verified'))) else 0
        phone_verified_at = now_ts if data.get('phone_verified') else None
        avail_status = str(data.get('availability_status') or 'Available').strip()

        has_explicit_gps = geocoding_service.is_valid_coordinates(data.get('latitude'), data.get('longitude'))
        lat, lng, _ = _resolve_coordinates(
            data,
            address=data.get('address', ''),
            pincode=data.get('pincode', ''),
            district=data.get('prev_location', '')
        )
        if lat is None and existing and existing.get('latitude') is not None:
            lat, lng = existing.get('latitude'), existing.get('longitude')

        gps_consent = 1 if (data.get('gps_consent') or has_explicit_gps) else (int(existing.get('gps_consent') or 0) if existing else 0)
        loc_updated = now_ts if lat is not None else None
        pref_radius = int(geocoding_service.parse_radius_km(data.get('preferred_radius_km'), default=10.0))
        sms_consent = 1 if data.get('sms_notifications_consent') else 0
        wa_consent = 1 if data.get('whatsapp_notifications_consent') else 0

        cursor.execute('''
        INSERT INTO workers (
            id, name, mobile, age, gender, address, pincode, aadhar,
            primary_category, skills, work_mode, wage, experience,
            last_employer, prev_location, work_desc, projects, education,
            certs, languages, available_days, start_time, end_time, travel,
            tools, emergency_contact, status, availability_status,
            latitude, longitude, location_updated_at, preferred_radius_km, gps_consent,
            sms_notifications_consent, whatsapp_notifications_consent,
            phone_verified, phone_verified_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mobile) DO UPDATE SET
            name=excluded.name,
            age=excluded.age,
            gender=excluded.gender,
            address=excluded.address,
            pincode=excluded.pincode,
            aadhar=CASE WHEN excluded.aadhar != '' THEN excluded.aadhar ELSE workers.aadhar END,
            primary_category=excluded.primary_category,
            skills=excluded.skills,
            work_mode=excluded.work_mode,
            wage=excluded.wage,
            experience=excluded.experience,
            last_employer=excluded.last_employer,
            prev_location=excluded.prev_location,
            work_desc=excluded.work_desc,
            projects=excluded.projects,
            education=excluded.education,
            certs=excluded.certs,
            languages=excluded.languages,
            available_days=excluded.available_days,
            start_time=excluded.start_time,
            end_time=excluded.end_time,
            travel=excluded.travel,
            tools=excluded.tools,
            emergency_contact=excluded.emergency_contact,
            availability_status=excluded.availability_status,
            latitude=COALESCE(excluded.latitude, workers.latitude),
            longitude=COALESCE(excluded.longitude, workers.longitude),
            location_updated_at=COALESCE(excluded.location_updated_at, workers.location_updated_at),
            preferred_radius_km=excluded.preferred_radius_km,
            gps_consent=CASE WHEN excluded.gps_consent = 1 THEN 1 ELSE workers.gps_consent END,
            sms_notifications_consent=excluded.sms_notifications_consent,
            whatsapp_notifications_consent=excluded.whatsapp_notifications_consent,
            phone_verified=CASE WHEN excluded.phone_verified = 1 THEN 1 ELSE workers.phone_verified END,
            phone_verified_at=COALESCE(excluded.phone_verified_at, workers.phone_verified_at),
            updated_at=excluded.updated_at
        ''', (
            worker_id, str(data.get('name', '')).strip(), mobile, data.get('age'), data.get('gender'),
            data.get('address'), data.get('pincode'), masked_aadhar, data.get('primary_category'),
            skills_json, data.get('work_mode', 'Daily Contract'), data.get('wage', '₹500'),
            data.get('experience', '1–2 years'), data.get('last_employer', ''), data.get('prev_location', ''),
            data.get('work_desc', ''), data.get('projects', ''), data.get('education', ''),
            data.get('certs', ''), languages_json, days_json,
            data.get('start_time', '8:00 AM'), data.get('end_time', '6:00 PM'),
            data.get('travel', 'Local area only'), data.get('tools', 'Yes, fully equipped'),
            data.get('emergency_contact', ''), data.get('status', 'Registered'), avail_status,
            lat, lng, loc_updated, pref_radius, gps_consent,
            sms_consent, wa_consent,
            phone_verified, phone_verified_at, now_ts
        ))

        cursor.execute('SELECT * FROM workers WHERE mobile = ?', (mobile,))
        saved = _hydrate_worker(cursor.fetchone())

        if is_new_worker:
            _insert_notification(
                conn, cursor,
                'admin', 'all',
                f"New Worker Registered: {saved['name']}",
                f"{saved['name']} ({saved['primary_category'] or 'Worker'}) registered from {saved['address'] or 'Local Area'}. Daily rate: {saved['wage']}.",
                notif_type='worker_registered',
                related_type='worker',
                related_id=saved['id'],
                dedup_key=f"worker_reg:{saved['id']}"
            )

        return saved


def get_employer_linked_worker_ids(employer_id: str) -> set:
    """Returns worker IDs who applied to or are assigned on any job owned by this employer."""
    if not employer_id:
        return set()
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT DISTINCT a.worker_id
        FROM applications a
        JOIN jobs j ON a.job_id = j.id
        WHERE j.employer_id = ? OR j.admin_id = ?
        ''', (employer_id, employer_id))
        return {r['worker_id'] for r in cursor.fetchall()}


def get_workers(query=None, trade=None, status=None, ref_lat=None, ref_lng=None, radius_km=None):
    with db_transaction() as (conn, cursor):
        sql = 'SELECT * FROM workers WHERE 1=1'
        params = []

        if query:
            like_op = 'ILIKE' if conn.use_pg else 'LIKE'
            sql += f' AND (name {like_op} ? OR mobile {like_op} ? OR address {like_op} ? OR skills {like_op} ? OR COALESCE(pincode, \'\') {like_op} ?)'
            params.extend([f"%{query}%", f"%{query}%", f"%{query}%", f"%{query}%", f"%{query}%"])
        if trade:
            sql += ' AND primary_category = ?'
            params.append(trade)
        if status:
            sql += ' AND status = ?'
            params.append(status)

        sql += ' ORDER BY created_at DESC'
        cursor.execute(sql, params)
        rows = [_hydrate_worker(r) for r in cursor.fetchall()]

        has_ref = geocoding_service.is_valid_coordinates(ref_lat, ref_lng)
        max_km = float(radius_km) if radius_km is not None else None
        out = []
        for w in rows:
            dist = geocoding_service.haversine_km(ref_lat, ref_lng, w.get('latitude'), w.get('longitude')) if has_ref else None
            w['distance_km'] = dist
            if max_km is not None and has_ref:
                if dist is None or dist > max_km:
                    continue
            out.append(w)

        if has_ref:
            out.sort(key=lambda item: (item['distance_km'] is None, item['distance_km'] if item['distance_km'] is not None else 999999))
        return out


def get_worker_by_mobile(mobile: str):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        cursor.execute('SELECT * FROM workers WHERE mobile = ?', (clean_mobile,))
        return _hydrate_worker(cursor.fetchone())


def get_worker_by_id(worker_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM workers WHERE id = ?', (worker_id,))
        return _hydrate_worker(cursor.fetchone())


def update_worker(worker_id: str, data: dict):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM workers WHERE id = ?', (worker_id,))
        existing = cursor.fetchone()
        if not existing:
            return None

        allowed_fields = [
            'name', 'age', 'gender', 'address', 'pincode', 'primary_category',
            'work_mode', 'wage', 'experience', 'last_employer', 'prev_location',
            'work_desc', 'projects', 'education', 'certs', 'travel', 'tools',
            'status', 'availability_status', 'start_time', 'end_time', 'emergency_contact'
        ]
        updates = []
        params = []
        for field in allowed_fields:
            if field in data and data[field] is not None:
                updates.append(f'{field} = ?')
                params.append(data[field])

        if data.get('preferred_radius_km') is not None:
            updates.append('preferred_radius_km = ?')
            params.append(int(geocoding_service.parse_radius_km(data['preferred_radius_km'], default=10.0)))

        if data.get('sms_notifications_consent') is not None:
            updates.append('sms_notifications_consent = ?')
            params.append(1 if data['sms_notifications_consent'] else 0)
        if data.get('whatsapp_notifications_consent') is not None:
            updates.append('whatsapp_notifications_consent = ?')
            params.append(1 if data['whatsapp_notifications_consent'] else 0)

        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        has_gps = geocoding_service.is_valid_coordinates(data.get('latitude'), data.get('longitude'))
        addr_changed = ('address' in data or 'pincode' in data)
        if has_gps:
            updates.extend(['latitude = ?', 'longitude = ?', 'location_updated_at = ?', 'gps_consent = ?'])
            params.extend([round(float(data['latitude']), 6), round(float(data['longitude']), 6), now_ts, 1])
        elif addr_changed:
            geo = geocoding_service.geocode_location(
                address=data.get('address', existing.get('address', '')),
                pincode=data.get('pincode', existing.get('pincode', '')),
                district=data.get('prev_location', existing.get('prev_location', ''))
            )
            if geo.get('found'):
                updates.extend(['latitude = ?', 'longitude = ?', 'location_updated_at = ?'])
                params.extend([geo['latitude'], geo['longitude'], now_ts])

        if data.get('aadhar'):
            updates.append('aadhar = ?')
            params.append(mask_aadhar(data['aadhar']))

        for json_field in ['skills', 'languages', 'available_days']:
            if json_field in data and data[json_field] is not None:
                val = json.dumps(data[json_field]) if isinstance(data[json_field], list) else data[json_field]
                updates.append(f'{json_field} = ?')
                params.append(val)

        if updates:
            updates.append('updated_at = ?')
            params.append(now_ts)
            params.append(worker_id)
            cursor.execute(f"UPDATE workers SET {', '.join(updates)} WHERE id = ?", params)

        cursor.execute('SELECT * FROM workers WHERE id = ?', (worker_id,))
        return _hydrate_worker(cursor.fetchone())


def parse_wage_amount(val) -> float:
    """Extracts numeric daily wage from strings like '₹650/day' or numeric values."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return max(0.0, round(float(val), 2))
    m = re.search(r'\d+(?:\.\d+)?', str(val).replace(',', ''))
    return max(0.0, round(float(m.group(0)), 2)) if m else 0.0


def confirm_worker_direct(worker_id: str, job_id: str = None, agreed_daily_wage: float = None):
    with db_transaction() as (conn, cursor):
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        eff_wage = float(agreed_daily_wage) if (agreed_daily_wage is not None and float(agreed_daily_wage) > 0) else None
        if job_id:
            if eff_wage is None:
                cursor.execute('SELECT daily_wage FROM jobs WHERE id = ?', (job_id,))
                jrow = cursor.fetchone()
                if jrow:
                    eff_wage = parse_wage_amount(jrow.get('daily_wage')) or None
            cursor.execute('''
            UPDATE applications
            SET status = 'Accepted', reviewed_at = ?,
                agreed_daily_wage = COALESCE(?, agreed_daily_wage)
            WHERE job_id = ? AND worker_id = ?
            ''', (now_ts, eff_wage, job_id, worker_id))
        else:
            cursor.execute('''
            UPDATE applications
            SET status = 'Accepted', reviewed_at = ?,
                agreed_daily_wage = COALESCE(?, agreed_daily_wage)
            WHERE worker_id = ? AND status IN ('Applied', 'Pending')
            ''', (now_ts, eff_wage, worker_id))

        cursor.execute("UPDATE workers SET status = 'Confirmed', updated_at = ? WHERE id = ?", (now_ts, worker_id))

        cursor.execute('SELECT name FROM workers WHERE id = ?', (worker_id,))
        w = cursor.fetchone()
        if w:
            _insert_notification(
                conn, cursor,
                'worker', worker_id,
                'Application Accepted!',
                f"Great news {w['name']}! Your daily work slot has been confirmed by the employer.",
                notif_type='application_accepted',
                job_id=job_id,
                related_type='job' if job_id else 'worker',
                related_id=job_id or worker_id
            )

        return {'success': True, 'worker_id': worker_id, 'status': 'Accepted', 'agreed_daily_wage': eff_wage}


def _dispatch_consented_external_for_targets(targets: list):
    """Best-effort post-commit SMS/WhatsApp dispatch respecting consent & provider approvals."""
    for t in targets or []:
        mobile = t.get('mobile')
        title = t.get('title', 'Labour Link Update')
        message = t.get('message', '')
        if t.get('sms_notifications_consent'):
            sms_service.dispatch_external_notification('sms', mobile, title, message, user_consented=True, max_retries=1)
        if t.get('whatsapp_notifications_consent'):
            sms_service.dispatch_external_notification('whatsapp', mobile, title, message, user_consented=True, max_retries=1)


def get_worker_applications(worker_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT a.id AS application_id, a.job_id, a.distance_km, a.status,
               a.applied_at, a.reviewed_at, a.withdrawn_at, a.completed_at, a.employer_note,
               a.agreed_daily_wage,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               j.work_type, j.required_skills, j.work_date, j.start_time, j.duration,
               COALESCE(NULLIF(j.working_hours, ''), j.start_time) AS working_hours,
               j.daily_wage, j.site_address, j.district, j.status AS job_status,
               COALESCE(j.employer_id, j.admin_id) AS employer_id,
               j.latitude AS job_lat, j.longitude AS job_lng,
               w.latitude AS worker_lat, w.longitude AS worker_lng,
               e.name AS employer_name, e.company AS employer_company,
               COALESCE(e.is_verified, 0) AS employer_verified,
               COALESCE(e.rating_avg, 0.0) AS employer_rating_avg,
               COALESCE(e.total_ratings, 0) AS employer_total_ratings,
               (SELECT COUNT(*) FROM reviews r
                WHERE r.job_id = a.job_id AND r.reviewer_type = 'worker' AND r.reviewer_id = a.worker_id
                  AND r.target_type = 'employer') AS review_count_by_me
        FROM applications a
        JOIN jobs j ON a.job_id = j.id
        JOIN workers w ON a.worker_id = w.id
        LEFT JOIN employers e ON COALESCE(j.employer_id, j.admin_id) = e.id
        WHERE a.worker_id = ?
        ORDER BY a.applied_at DESC, a.id DESC
        ''', (worker_id,))
        rows = cursor.fetchall()
        for r in rows:
            r['required_skills'] = _parse_json_list(r.get('required_skills'))
            r['employer_verified'] = bool(r.get('employer_verified'))
            r['employer_rating_avg'] = round(float(r.get('employer_rating_avg') or 0.0), 2)
            r['employer_total_ratings'] = int(r.get('employer_total_ratings') or 0)
            r['already_reviewed'] = bool(int(r.pop('review_count_by_me', 0) or 0) > 0)
            if r.get('agreed_daily_wage') is None:
                parsed = parse_wage_amount(r.get('daily_wage'))
                r['agreed_daily_wage'] = parsed if parsed > 0 else None
            if r.get('distance_km') is None:
                r['distance_km'] = geocoding_service.haversine_km(
                    r.get('worker_lat'), r.get('worker_lng'), r.get('job_lat'), r.get('job_lng')
                )
            for priv in ('job_lat', 'job_lng', 'worker_lat', 'worker_lng'):
                r.pop(priv, None)
        return rows


def get_worker_work_history(worker_id: str):
    """Returns accepted/completed jobs, application summary counts, and wage totals for the worker."""
    apps = get_worker_applications(worker_id)
    summary = {
        'applied': sum(1 for a in apps if a['status'] in ('Applied', 'Pending')),
        'accepted': sum(1 for a in apps if a['status'] in ('Accepted', 'Confirmed')),
        'completed': sum(1 for a in apps if a['status'] == 'Completed'),
        'rejected': sum(1 for a in apps if a['status'] == 'Rejected'),
        'withdrawn': sum(1 for a in apps if a['status'] == 'Withdrawn'),
    }
    accepted_jobs = [a for a in apps if a['status'] in ('Accepted', 'Confirmed')]
    completed_jobs = [a for a in apps if a['status'] == 'Completed']
    return {
        'summary': summary,
        'applications': apps,
        'accepted_jobs': accepted_jobs,
        'completed_jobs': completed_jobs,
    }


# --- JOB & APPLICATION WORKFLOW OPERATIONS ---

VALID_APPLICATION_STATUSES = {'Applied', 'Pending', 'Accepted', 'Rejected', 'Withdrawn', 'Completed'}


def _hydrate_job(row: dict) -> dict:
    if not row:
        return None
    j = dict(row)
    j['required_skills'] = _parse_json_list(j.get('required_skills'))
    if not j.get('job_title'):
        j['job_title'] = j.get('work_type') or 'General Work'
    if not j.get('working_hours'):
        dur = j.get('duration') or ''
        st = j.get('start_time') or ''
        j['working_hours'] = f"{st} ({dur})".strip() if st and dur else (st or dur)
    j['radius_km'] = float(j.get('radius_km') or geocoding_service.parse_radius_km(j.get('radius'), default=10.0))
    j['employer'] = {
        'name': j.get('employer_name') or 'Employer',
        'company': j.get('employer_company') or '',
        'region': j.get('employer_region') or j.get('district') or '',
        'is_verified': bool(j.get('employer_verified')),
        'rating_avg': round(float(j.get('employer_rating_avg') or 0.0), 2),
        'total_ratings': int(j.get('employer_total_ratings') or 0),
    }
    return j


def create_job(data: dict):
    ext_targets = []
    saved_job = None
    with db_transaction() as (conn, cursor):
        icons = {
            'Construction & Building': '🏗',
            'Plumbing': '🔧',
            'Electrical Work': '⚡',
            'Carpentry & Furniture': '🪵',
            'Painting & Whitewashing': '🎨',
            'Farming & Agriculture': '🌾',
            'Loading & Unloading': '🚚',
            'Domestic Help & Cleaning': '🏠',
            'Driving & Transport': '🚗',
            'Welding & Fabrication': '🪚',
            'Masonry & Tiling': '🧱'
        }
        work_type = str(data.get('work_type', 'General Labor')).strip()
        job_title = str(data.get('job_title') or data.get('title') or work_type).strip()
        site_address = str(data.get('site_address', '')).strip()
        pincode = str(data.get('pincode', '') or '').strip()
        landmark = str(data.get('landmark', '') or '').strip()
        district = str(data.get('district', '') or '').strip()
        work_date = str(data.get('work_date') or datetime.now().strftime('%Y-%m-%d')).strip()
        start_time = str(data.get('start_time', '8:00 AM')).strip()
        duration = str(data.get('duration', 'Full day (8 hrs)')).strip()
        working_hours = str(data.get('working_hours') or f"{start_time} ({duration})").strip()
        radius_km = geocoding_service.parse_radius_km(data.get('radius_km') or data.get('radius'), default=10.0)
        radius_str = data.get('radius') or f"{int(radius_km) if radius_km.is_integer() else radius_km} km"

        req_skills_raw = data.get('required_skills')
        if isinstance(req_skills_raw, list):
            parsed_req_skills = req_skills_raw
        elif isinstance(req_skills_raw, str) and req_skills_raw.strip():
            parsed_req_skills = [s.strip() for s in req_skills_raw.split(',') if s.strip()] if not req_skills_raw.strip().startswith('[') else _parse_json_list(req_skills_raw)
        else:
            parsed_req_skills = [work_type]
        req_skills_json = json.dumps(parsed_req_skills)
        icon = icons.get(work_type, '📋')

        cursor.execute('''
        SELECT * FROM jobs
        WHERE LOWER(TRIM(COALESCE(NULLIF(job_title, ''), work_type))) = LOWER(?)
          AND LOWER(TRIM(site_address)) = LOWER(?)
          AND work_date = ?
          AND start_time = ?
          AND status NOT IN ('closed', 'completed')
        LIMIT 1
        ''', (job_title, site_address, work_date, start_time))
        existing_job = cursor.fetchone()
        if existing_job:
            existing_job['duplicate'] = True
            return _hydrate_job(existing_job)

        employer_ref = data.get('employer_id') or data.get('admin_id')
        valid_employer_id = None
        if employer_ref:
            cursor.execute('SELECT id FROM employers WHERE id = ?', (employer_ref,))
            if cursor.fetchone():
                valid_employer_id = employer_ref

        lat, lng, geo_src = _resolve_coordinates(
            data, address=site_address, pincode=pincode, district=district, landmark=landmark
        )

        job_id = f"JOB-{secrets.randbelow(900000) + 100000}"
        cursor.execute('''
        INSERT INTO jobs (
            id, admin_id, employer_id, job_title, work_type, required_skills, icon,
            worker_count, skill_level, work_date, start_time, duration, working_hours,
            daily_wage, job_desc, special_req, site_address, pincode, landmark,
            district, radius, radius_km, latitude, longitude, geocoded_source, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            job_id, employer_ref, valid_employer_id, job_title, work_type, req_skills_json, icon,
            int(data.get('worker_count', 3)), data.get('skill_level', 'Any'),
            work_date, start_time, duration, working_hours,
            str(data.get('daily_wage', '500')), data.get('job_desc', ''),
            data.get('special_req', ''), site_address, pincode,
            landmark, district,
            radius_str, radius_km, lat, lng, geo_src, data.get('status', 'open')
        ))

        # Match eligible local workers individually by location radius & skills (no blind 'all' spam when geo available)
        cursor.execute('''
        SELECT id, name, mobile, primary_category, skills, address, pincode,
               latitude, longitude, availability_status,
               sms_notifications_consent, whatsapp_notifications_consent
        FROM workers
        ''')
        workers = cursor.fetchall()
        job_loc_label = district or site_address or 'your area'
        matched_count = 0
        for w in workers:
            if str(w.get('availability_status') or 'Available').lower() == 'unavailable':
                continue
            w_skills = _parse_json_list(w.get('skills'))
            if not _skills_overlap(work_type, parsed_req_skills, w.get('primary_category'), w_skills):
                continue

            dist_km = None
            if lat is not None and lng is not None and geocoding_service.is_valid_coordinates(w.get('latitude'), w.get('longitude')):
                dist_km = geocoding_service.haversine_km(lat, lng, w['latitude'], w['longitude'])
                if dist_km is None or dist_km > radius_km:
                    continue
            else:
                w_pin = str(w.get('pincode') or '').strip()
                w_addr = str(w.get('address') or '').lower()
                d_tok = district.split('–')[-1].strip().lower() if district else ''
                pin_match = bool(pincode and w_pin and pincode == w_pin)
                area_match = bool(d_tok and d_tok in w_addr) or bool(site_address and any(tok in w_addr for tok in re.split(r'[\s,]+', site_address.lower()) if len(tok) >= 4))
                if (pincode or district) and (w_pin or w_addr) and not (pin_match or area_match):
                    continue

            matched_count += 1
            dist_txt = f" ({dist_km} km away)" if dist_km is not None else ""
            title = f"Matching Job Near You: {job_title}"
            msg = (
                f"{data.get('worker_count', 3)} workers needed in {job_loc_label}{dist_txt} on {work_date} "
                f"at {start_time}. ₹{data.get('daily_wage', '500')}/day."
            )
            _insert_notification(
                conn, cursor,
                'worker', w['id'],
                title, msg,
                notif_type='job_matched',
                job_id=job_id,
                related_type='job',
                related_id=job_id,
                dedup_key=f"job_match:{job_id}:{w['id']}"
            )
            if w.get('sms_notifications_consent') or w.get('whatsapp_notifications_consent'):
                ext_targets.append({
                    'mobile': w.get('mobile'),
                    'title': title,
                    'message': msg,
                    'sms_notifications_consent': bool(w.get('sms_notifications_consent')),
                    'whatsapp_notifications_consent': bool(w.get('whatsapp_notifications_consent')),
                })

        cursor.execute('''
        SELECT j.*,
               MAX(e.name) AS employer_name,
               MAX(e.company) AS employer_company,
               MAX(e.region) AS employer_region,
               MAX(COALESCE(e.is_verified, 0)) AS employer_verified,
               MAX(COALESCE(e.rating_avg, 0.0)) AS employer_rating_avg,
               MAX(COALESCE(e.total_ratings, 0)) AS employer_total_ratings,
               0 AS registered_count,
               0 AS accepted_count
        FROM jobs j
        LEFT JOIN employers e ON COALESCE(j.employer_id, j.admin_id) = e.id
        WHERE j.id = ?
        GROUP BY j.id
        ''', (job_id,))
        saved_job = _hydrate_job(cursor.fetchone())
        saved_job['duplicate'] = False
        saved_job['matched_workers_notified'] = matched_count

    _dispatch_consented_external_for_targets(ext_targets)
    return saved_job


def get_jobs(status=None, query=None, location=None, skill=None, employer_id=None, ref_lat=None, ref_lng=None, radius_km=None, include_moderated: bool = False):
    has_ref = geocoding_service.is_valid_coordinates(ref_lat, ref_lng)
    eff_lat = float(ref_lat) if has_ref else None
    eff_lng = float(ref_lng) if has_ref else None
    parsed_radius = float(radius_km) if radius_km is not None and str(radius_km).strip() != '' else None

    # If user searches by area/pincode + radius without explicit GPS, geocode the search center
    loc_text_filter = location
    if location and parsed_radius is not None and not has_ref:
        geo = geocoding_service.geocode_location(address=location, pincode=location, district=location)
        if geo.get('found'):
            eff_lat, eff_lng = geo['latitude'], geo['longitude']
            has_ref = True
            loc_text_filter = None

    with db_transaction() as (conn, cursor):
        like_op = 'ILIKE' if conn.use_pg else 'LIKE'
        sql = '''
        SELECT j.*,
               MAX(e.name) AS employer_name,
               MAX(e.company) AS employer_company,
               MAX(e.region) AS employer_region,
               MAX(COALESCE(e.is_verified, 0)) AS employer_verified,
               MAX(COALESCE(e.rating_avg, 0.0)) AS employer_rating_avg,
               MAX(COALESCE(e.total_ratings, 0)) AS employer_total_ratings,
               COUNT(CASE WHEN a.status NOT IN ('Rejected', 'Withdrawn') THEN 1 END) AS registered_count,
               COUNT(CASE WHEN a.status IN ('Accepted', 'Confirmed', 'Completed') THEN 1 END) AS accepted_count
        FROM jobs j
        LEFT JOIN employers e ON COALESCE(j.employer_id, j.admin_id) = e.id
        LEFT JOIN applications a ON j.id = a.job_id
        WHERE 1=1
        '''
        params = []
        if status:
            sql += ' AND j.status = ?'
            params.append(status)
        elif not include_moderated:
            sql += " AND COALESCE(j.status, 'open') NOT IN ('suspended', 'removed')"
        if employer_id:
            sql += ' AND (j.employer_id = ? OR j.admin_id = ?)'
            params.extend([employer_id, employer_id])
        if query:
            sql += f" AND (COALESCE(j.job_title, '') {like_op} ? OR j.work_type {like_op} ? OR COALESCE(j.job_desc, '') {like_op} ? OR COALESCE(j.required_skills, '') {like_op} ? OR j.site_address {like_op} ?)"
            qpat = f"%{query}%"
            params.extend([qpat, qpat, qpat, qpat, qpat])
        if loc_text_filter:
            sql += f" AND (COALESCE(j.district, '') {like_op} ? OR j.site_address {like_op} ? OR COALESCE(j.pincode, '') {like_op} ? OR COALESCE(j.landmark, '') {like_op} ?)"
            lpat = f"%{loc_text_filter}%"
            params.extend([lpat, lpat, lpat, lpat])
        if skill:
            sql += f" AND (j.work_type {like_op} ? OR COALESCE(j.required_skills, '') {like_op} ?)"
            spat = f"%{skill}%"
            params.extend([spat, spat])

        sql += ' GROUP BY j.id ORDER BY j.created_at DESC'
        cursor.execute(sql, params)
        jobs = [_hydrate_job(r) for r in cursor.fetchall()]

        out = []
        for j in jobs:
            dist = geocoding_service.haversine_km(eff_lat, eff_lng, j.get('latitude'), j.get('longitude')) if has_ref else None
            j['distance_km'] = dist
            if parsed_radius is not None and has_ref:
                if dist is None or dist > parsed_radius:
                    continue
            out.append(j)

        if has_ref:
            out.sort(key=lambda item: (item['distance_km'] is None, item['distance_km'] if item['distance_km'] is not None else 999999))
        return out


def update_job(job_id: str, data: dict):
    ext_targets = []
    updated_job = None
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        old_job = cursor.fetchone()
        if not old_job:
            return None

        if data.get('worker_count') is not None:
            new_count = int(data['worker_count'])
            cursor.execute(
                "SELECT COUNT(*) AS cnt FROM applications WHERE job_id = ? AND status IN ('Accepted', 'Confirmed')",
                (job_id,)
            )
            acc = cursor.fetchone()['cnt']
            if new_count < acc:
                raise ValueError(f"Cannot reduce worker count below currently accepted workers ({acc}).")

        allowed = [
            'status', 'job_title', 'work_type', 'daily_wage', 'worker_count',
            'work_date', 'start_time', 'duration', 'working_hours', 'job_desc',
            'special_req', 'site_address', 'district', 'pincode', 'landmark',
            'skill_level', 'radius'
        ]
        updates = []
        params = []
        for field in allowed:
            if field in data and data[field] is not None:
                updates.append(f'{field} = ?')
                params.append(data[field])

        if 'radius' in data or 'radius_km' in data:
            rk = geocoding_service.parse_radius_km(data.get('radius_km') or data.get('radius'), default=10.0)
            updates.append('radius_km = ?')
            params.append(rk)

        if 'required_skills' in data and data['required_skills'] is not None:
            rs = data['required_skills']
            val = json.dumps(rs) if isinstance(rs, list) else json.dumps([s.strip() for s in str(rs).split(',') if s.strip()])
            updates.append('required_skills = ?')
            params.append(val)

        # Update or re-geocode coordinates if location changed
        if geocoding_service.is_valid_coordinates(data.get('latitude'), data.get('longitude')):
            updates.extend(['latitude = ?', 'longitude = ?', 'geocoded_source = ?'])
            params.extend([round(float(data['latitude']), 6), round(float(data['longitude']), 6), data.get('geocoded_source') or 'employer_gps'])
        elif any(k in data for k in ('site_address', 'pincode', 'district', 'landmark')):
            geo = geocoding_service.geocode_location(
                address=data.get('site_address', old_job.get('site_address', '')),
                pincode=data.get('pincode', old_job.get('pincode', '')),
                district=data.get('district', old_job.get('district', '')),
                landmark=data.get('landmark', old_job.get('landmark', ''))
            )
            if geo.get('found'):
                updates.extend(['latitude = ?', 'longitude = ?', 'geocoded_source = ?'])
                params.extend([geo['latitude'], geo['longitude'], geo.get('provider', 'geocoded')])

        sched_fields = ('work_date', 'start_time', 'duration', 'working_hours', 'site_address')
        schedule_changed = any(
            (f in data and data[f] is not None and str(data[f]).strip() != str(old_job.get(f) or '').strip())
            for f in sched_fields
        )
        if schedule_changed:
            updates.append('schedule_reminder_sent = 0')

        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        if updates:
            updates.append('updated_at = ?')
            params.append(now_ts)
            params.append(job_id)
            cursor.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?", params)

        cursor.execute('''
        SELECT j.*,
               MAX(e.name) AS employer_name,
               MAX(e.company) AS employer_company,
               MAX(e.region) AS employer_region,
               MAX(COALESCE(e.is_verified, 0)) AS employer_verified,
               MAX(COALESCE(e.rating_avg, 0.0)) AS employer_rating_avg,
               MAX(COALESCE(e.total_ratings, 0)) AS employer_total_ratings
        FROM jobs j
        LEFT JOIN employers e ON COALESCE(j.employer_id, j.admin_id) = e.id
        WHERE j.id = ?
        GROUP BY j.id
        ''', (job_id,))
        updated_job = _hydrate_job(cursor.fetchone())

        if schedule_changed and updated_job:
            cursor.execute('''
            SELECT DISTINCT w.id AS worker_id, w.mobile, w.sms_notifications_consent, w.whatsapp_notifications_consent
            FROM applications a
            JOIN workers w ON a.worker_id = w.id
            WHERE a.job_id = ? AND a.status IN ('Applied', 'Pending', 'Accepted', 'Confirmed')
            ''', (job_id,))
            affected_workers = cursor.fetchall()
            job_title = updated_job.get('job_title') or updated_job.get('work_type') or 'Job'
            new_sched_msg = (
                f"Schedule updated for '{job_title}': {updated_job.get('work_date')} · "
                f"{updated_job.get('working_hours') or updated_job.get('start_time')} at {updated_job.get('site_address')}."
            )
            sched_sig = hashlib.sha256(new_sched_msg.encode('utf-8')).hexdigest()[:12]
            for aw in affected_workers:
                _insert_notification(
                    conn, cursor,
                    'worker', aw['worker_id'],
                    f"Schedule Changed: {job_title}",
                    new_sched_msg,
                    notif_type='schedule_changed',
                    job_id=job_id,
                    related_type='job',
                    related_id=job_id,
                    dedup_key=f"sched_chg:{job_id}:{aw['worker_id']}:{sched_sig}"
                )
                if aw.get('sms_notifications_consent') or aw.get('whatsapp_notifications_consent'):
                    ext_targets.append({
                        'mobile': aw.get('mobile'),
                        'title': f"Schedule Changed: {job_title}",
                        'message': new_sched_msg,
                        'sms_notifications_consent': bool(aw.get('sms_notifications_consent')),
                        'whatsapp_notifications_consent': bool(aw.get('whatsapp_notifications_consent')),
                    })

    _dispatch_consented_external_for_targets(ext_targets)
    return updated_job


def complete_job(job_id: str) -> dict:
    """Marks job completed and transitions all Accepted/Confirmed applications to Completed with worker notifications."""
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            return None

        job_title = job.get('job_title') or job.get('work_type') or 'Job'
        cursor.execute(
            "UPDATE jobs SET status = 'completed', completed_at = ?, updated_at = ? WHERE id = ?",
            (now_ts, now_ts, job_id)
        )

        cursor.execute(
            "SELECT id, worker_id FROM applications WHERE job_id = ? AND status IN ('Accepted', 'Confirmed')",
            (job_id,)
        )
        accepted_apps = cursor.fetchall()
        for app_row in accepted_apps:
            cursor.execute(
                "UPDATE applications SET status = 'Completed', completed_at = ?, reviewed_at = COALESCE(reviewed_at, ?) WHERE id = ?",
                (now_ts, now_ts, app_row['id'])
            )
            _insert_notification(
                conn, cursor,
                'worker', app_row['worker_id'],
                f"Job Completed: {job_title}",
                f"'{job_title}' at {job.get('site_address') or 'work site'} has been marked completed.",
                notif_type='application_status',
                job_id=job_id,
                related_type='application',
                related_id=app_row['id'],
                dedup_key=f"app_done:{app_row['id']}"
            )

        _insert_notification(
            conn, cursor,
            'admin', job.get('employer_id') or 'all',
            f"Job Completed: {job_title}",
            f"Marked '{job_title}' complete with {len(accepted_apps)} worker assignments completed.",
            notif_type='job_completed',
            job_id=job_id,
            related_type='job',
            related_id=job_id,
            dedup_key=f"job_done:{job_id}"
        )
        return {'success': True, 'job_id': job_id, 'status': 'completed', 'completed_workers': len(accepted_apps)}


def delete_job(job_id: str) -> bool:
    with db_transaction() as (conn, cursor):
        cursor.execute('DELETE FROM applications WHERE job_id = ?', (job_id,))
        cursor.execute('DELETE FROM jobs WHERE id = ?', (job_id,))
        return True


def apply_for_job(job_id: str, worker_id: str, distance_km: float = None):
    ext_targets = []
    res_obj = None
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise ValueError('Job not found')
        if job.get('status') in ('closed', 'completed', 'suspended', 'removed'):
            raise ValueError('This job is no longer accepting applications.')

        cursor.execute('SELECT id, name, primary_category, mobile, latitude, longitude, is_active FROM workers WHERE id = ?', (worker_id,))
        worker = cursor.fetchone()
        if not worker:
            raise ValueError('Worker profile not found. Complete registration first.')
        if worker.get('is_active') is not None and int(worker.get('is_active')) == 0:
            raise PermissionError('Your worker account is suspended.')

        computed_dist = geocoding_service.haversine_km(
            worker.get('latitude'), worker.get('longitude'),
            job.get('latitude'), job.get('longitude')
        )

        cursor.execute('SELECT * FROM applications WHERE job_id = ? AND worker_id = ?', (job_id, worker_id))
        existing_app = cursor.fetchone()
        if existing_app:
            return {
                'success': True,
                'already_applied': True,
                'application_id': existing_app['id'],
                'job_id': job_id,
                'worker_id': worker_id,
                'distance_km': existing_app.get('distance_km') if existing_app.get('distance_km') is not None else computed_dist,
                'status': existing_app.get('status', 'Applied')
            }

        cursor.execute('''
        INSERT INTO applications (job_id, worker_id, distance_km, status)
        VALUES (?, ?, ?, 'Applied')
        ON CONFLICT(job_id, worker_id) DO NOTHING
        ''', (job_id, worker_id, computed_dist))

        cursor.execute('SELECT * FROM applications WHERE job_id = ? AND worker_id = ?', (job_id, worker_id))
        saved_app = cursor.fetchone()
        job_title = job.get('job_title') or job.get('work_type') or 'Job'
        emp_id = job.get('employer_id') or job.get('admin_id') or 'all'
        dist_note = f" ({computed_dist} km away)" if computed_dist is not None else ""

        _insert_notification(
            conn, cursor,
            'admin', emp_id,
            f"New Application: {worker['name']}",
            f"{worker['name']}{dist_note} applied for '{job_title}' at {job.get('site_address') or ''}.",
            notif_type='worker_applied',
            job_id=job_id,
            related_type='application',
            related_id=saved_app['id'] if saved_app else None,
            dedup_key=f"app_applied:{job_id}:{worker_id}"
        )

        if emp_id and emp_id != 'all':
            cursor.execute('SELECT mobile, sms_notifications_consent, whatsapp_notifications_consent FROM employers WHERE id = ?', (emp_id,))
            emp = cursor.fetchone()
            if emp and (emp.get('sms_notifications_consent') or emp.get('whatsapp_notifications_consent')):
                ext_targets.append({
                    'mobile': emp.get('mobile'),
                    'title': f"New Application: {worker['name']}",
                    'message': f"{worker['name']} applied for '{job_title}'.",
                    'sms_notifications_consent': bool(emp.get('sms_notifications_consent')),
                    'whatsapp_notifications_consent': bool(emp.get('whatsapp_notifications_consent')),
                })

        res_obj = {
            'success': True,
            'already_applied': False,
            'application_id': saved_app['id'] if saved_app else None,
            'job_id': job_id,
            'worker_id': worker_id,
            'distance_km': computed_dist,
            'status': 'Applied'
        }

    _dispatch_consented_external_for_targets(ext_targets)
    return res_obj


def get_application_by_id(app_id: int):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM applications WHERE id = ?', (app_id,))
        return cursor.fetchone()


def get_employer_applications(employer_id: str = None, job_id: str = None, status: str = None):
    """Returns job applications scoped to an employer's jobs (or all jobs for platform_admin)."""
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT a.id AS application_id, a.job_id, a.worker_id, a.distance_km,
               a.status AS application_status, a.applied_at, a.reviewed_at, a.employer_note,
               a.agreed_daily_wage,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               j.work_type, j.worker_count, j.work_date, j.start_time, j.daily_wage,
               j.latitude AS job_lat, j.longitude AS job_lng,
               w.name, w.mobile, w.primary_category, w.experience, w.wage,
               w.skills, w.address, w.travel, w.availability_status,
               COALESCE(w.is_verified, 0) AS is_verified,
               COALESCE(w.rating_avg, 0.0) AS rating_avg,
               COALESCE(w.total_ratings, 0) AS total_ratings,
               w.latitude AS worker_lat, w.longitude AS worker_lng,
               (SELECT COUNT(*) FROM reviews r
                WHERE r.job_id = a.job_id AND r.reviewer_type = 'employer' AND r.target_type = 'worker'
                  AND r.target_id = a.worker_id) AS review_count_by_me
        FROM applications a
        JOIN jobs j ON a.job_id = j.id
        JOIN workers w ON a.worker_id = w.id
        WHERE 1=1
        '''
        params = []
        if employer_id:
            sql += ' AND (j.employer_id = ? OR j.admin_id = ?)'
            params.extend([employer_id, employer_id])
        if job_id:
            sql += ' AND a.job_id = ?'
            params.append(job_id)
        if status:
            sql += ' AND a.status = ?'
            params.append(status)

        sql += ' ORDER BY a.applied_at DESC, a.id DESC'
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        for r in rows:
            r['skills'] = _parse_json_list(r.get('skills'))
            r['is_verified'] = bool(r.get('is_verified'))
            r['rating_avg'] = round(float(r.get('rating_avg') or 0.0), 2)
            r['total_ratings'] = int(r.get('total_ratings') or 0)
            r['already_reviewed'] = bool(int(r.pop('review_count_by_me', 0) or 0) > 0)
            if r.get('agreed_daily_wage') is None:
                parsed = parse_wage_amount(r.get('daily_wage'))
                r['agreed_daily_wage'] = parsed if parsed > 0 else None
            if r.get('distance_km') is None:
                r['distance_km'] = geocoding_service.haversine_km(
                    r.get('worker_lat'), r.get('worker_lng'), r.get('job_lat'), r.get('job_lng')
                )
            for priv in ('job_lat', 'job_lng', 'worker_lat', 'worker_lng'):
                r.pop(priv, None)
        return rows


def review_application(app_id: int, new_status: str, actor_role: str, actor_id: str, note: str = '', agreed_daily_wage: float = None) -> dict:
    """
    Transitions application status strictly enforcing RBAC, valid transitions,
    worker_count slot capacity, agreed daily wage capture, and sending notifications on every change.
    """
    if new_status not in VALID_APPLICATION_STATUSES:
        raise ValueError(f"Invalid application status '{new_status}'.")

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    ext_targets = []
    out_app = None
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM applications WHERE id = ?', (app_id,))
        app_row = cursor.fetchone()
        if not app_row:
            raise LookupError('Application not found')

        cursor.execute('SELECT * FROM jobs WHERE id = ?', (app_row['job_id'],))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Associated job not found')

        cursor.execute(
            'SELECT id, name, mobile, sms_notifications_consent, whatsapp_notifications_consent FROM workers WHERE id = ?',
            (app_row['worker_id'],)
        )
        worker = cursor.fetchone()

        current_status = app_row['status']
        job_title = job.get('job_title') or job.get('work_type') or 'Job'

        if actor_role == 'worker':
            if app_row['worker_id'] != actor_id:
                raise PermissionError('You can only withdraw your own applications.')
            if new_status != 'Withdrawn':
                raise PermissionError('Workers can only withdraw their applications.')
            if current_status not in ('Applied', 'Pending'):
                raise ValueError(f"Cannot withdraw application that is already '{current_status}'.")

            cursor.execute(
                "UPDATE applications SET status = 'Withdrawn', withdrawn_at = ? WHERE id = ?",
                (now_ts, app_id)
            )
            emp_id = job.get('employer_id') or job.get('admin_id') or 'all'
            _insert_notification(
                conn, cursor,
                'admin', emp_id,
                f"Application Withdrawn: {worker['name'] if worker else app_row['worker_id']}",
                f"{worker['name'] if worker else 'A worker'} withdrew their application for '{job_title}'.",
                notif_type='application_withdrawn',
                job_id=job['id'],
                related_type='application',
                related_id=app_id,
                dedup_key=f"app_withdraw:{app_id}"
            )
            if emp_id and emp_id != 'all':
                cursor.execute('SELECT mobile, sms_notifications_consent, whatsapp_notifications_consent FROM employers WHERE id = ?', (emp_id,))
                emp = cursor.fetchone()
                if emp and (emp.get('sms_notifications_consent') or emp.get('whatsapp_notifications_consent')):
                    ext_targets.append({
                        'mobile': emp.get('mobile'),
                        'title': f"Application Withdrawn: {job_title}",
                        'message': f"{worker['name'] if worker else 'Worker'} withdrew their application for '{job_title}'.",
                        'sms_notifications_consent': bool(emp.get('sms_notifications_consent')),
                        'whatsapp_notifications_consent': bool(emp.get('whatsapp_notifications_consent')),
                    })
        elif actor_role in ('employer', 'platform_admin'):
            if actor_role == 'employer' and actor_id not in (job.get('employer_id'), job.get('admin_id')):
                raise PermissionError('You can only review applications for your own jobs.')
            if new_status not in ('Pending', 'Accepted', 'Rejected', 'Completed'):
                raise PermissionError(f"Employers cannot set status to '{new_status}'.")
            if current_status == 'Withdrawn':
                raise ValueError('Cannot review an application that the worker already withdrew.')

            if new_status == 'Accepted':
                cursor.execute(
                    "SELECT COUNT(*) AS cnt FROM applications WHERE job_id = ? AND status IN ('Accepted', 'Confirmed') AND id != ?",
                    (job['id'], app_id)
                )
                accepted_count = cursor.fetchone()['cnt']
                cap = int(job.get('worker_count') or 1)
                if accepted_count >= cap:
                    raise ValueError(f"CAPACITY_EXCEEDED: All {cap} worker positions for '{job_title}' are already filled.")

            eff_agreed_wage = app_row.get('agreed_daily_wage')
            if agreed_daily_wage is not None and float(agreed_daily_wage) > 0:
                eff_agreed_wage = round(float(agreed_daily_wage), 2)
            elif new_status == 'Accepted' and (eff_agreed_wage is None or float(eff_agreed_wage or 0) <= 0):
                parsed_jw = parse_wage_amount(job.get('daily_wage'))
                eff_agreed_wage = parsed_jw if parsed_jw > 0 else None

            comp_at = now_ts if new_status == 'Completed' else app_row.get('completed_at')
            cursor.execute(
                "UPDATE applications SET status = ?, reviewed_at = ?, completed_at = ?, employer_note = ?, agreed_daily_wage = ? WHERE id = ?",
                (new_status, now_ts, comp_at, note, eff_agreed_wage, app_id)
            )

            notif_type = (
                'application_accepted' if new_status == 'Accepted'
                else ('application_rejected' if new_status == 'Rejected' else 'application_status')
            )
            title = f"Application {new_status}: {job_title}"
            wage_note = f" Agreed daily wage: ₹{int(eff_agreed_wage) if float(eff_agreed_wage).is_integer() else eff_agreed_wage}/day." if (new_status == 'Accepted' and eff_agreed_wage) else ""
            msg = f"Your application for '{job_title}' ({job.get('work_date') or ''}) is now {new_status}.{wage_note}"
            _insert_notification(
                conn, cursor,
                'worker', app_row['worker_id'],
                title, msg,
                notif_type=notif_type,
                job_id=job['id'],
                related_type='application',
                related_id=app_id,
                dedup_key=f"app_status:{app_id}:{new_status}"
            )
            if worker and (worker.get('sms_notifications_consent') or worker.get('whatsapp_notifications_consent')):
                ext_targets.append({
                    'mobile': worker.get('mobile'),
                    'title': title,
                    'message': msg,
                    'sms_notifications_consent': bool(worker.get('sms_notifications_consent')),
                    'whatsapp_notifications_consent': bool(worker.get('whatsapp_notifications_consent')),
                })
        else:
            raise PermissionError('Unauthorized role for application update.')

        cursor.execute('SELECT * FROM applications WHERE id = ?', (app_id,))
        out_app = cursor.fetchone()

    _dispatch_consented_external_for_targets(ext_targets)
    return out_app


def confirm_worker(job_id: str, worker_id: str, actor_role: str = 'employer', actor_id: str = None, agreed_daily_wage: float = None):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT id FROM applications WHERE job_id = ? AND worker_id = ?', (job_id, worker_id))
        row = cursor.fetchone()
    if row:
        return review_application(row['id'], 'Accepted', actor_role=actor_role, actor_id=actor_id or '', agreed_daily_wage=agreed_daily_wage)
    return confirm_worker_direct(worker_id, job_id=job_id, agreed_daily_wage=agreed_daily_wage)


def get_job_workers(job_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT w.*, a.distance_km, a.status AS application_status, a.applied_at,
               a.agreed_daily_wage,
               j.daily_wage AS job_daily_wage,
               j.latitude AS job_lat, j.longitude AS job_lng
        FROM applications a
        JOIN workers w ON a.worker_id = w.id
        JOIN jobs j ON a.job_id = j.id
        WHERE a.job_id = ?
        ORDER BY a.applied_at ASC
        ''', (job_id,))
        rows = cursor.fetchall()
        for r in rows:
            r['skills'] = _parse_json_list(r.get('skills'))
            if r.get('agreed_daily_wage') is None:
                parsed = parse_wage_amount(r.get('job_daily_wage'))
                r['agreed_daily_wage'] = parsed if parsed > 0 else None
            if r.get('distance_km') is None:
                r['distance_km'] = geocoding_service.haversine_km(
                    r.get('latitude'), r.get('longitude'), r.get('job_lat'), r.get('job_lng')
                )
            r.pop('job_lat', None)
            r.pop('job_lng', None)
        return rows


# --- JOB INVITATION WORKFLOW ---

def create_job_invitation(job_id: str, employer_id: str, worker_id: str, message: str = '') -> dict:
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    ext_targets = []
    invite = None
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Job not found')
        if job.get('status') in ('closed', 'completed'):
            raise ValueError('Cannot invite workers to a closed or completed job.')

        cursor.execute(
            "SELECT COUNT(*) AS cnt FROM applications WHERE job_id = ? AND status IN ('Accepted', 'Confirmed')",
            (job_id,)
        )
        accepted_count = cursor.fetchone()['cnt']
        cap = int(job.get('worker_count') or 1)
        if accepted_count >= cap:
            raise ValueError(f"CAPACITY_EXCEEDED: All {cap} worker positions are already filled.")

        cursor.execute(
            'SELECT id, name, mobile, sms_notifications_consent, whatsapp_notifications_consent FROM workers WHERE id = ?',
            (worker_id,)
        )
        worker = cursor.fetchone()
        if not worker:
            raise LookupError('Worker not found')

        job_title = job.get('job_title') or job.get('work_type') or 'Job'
        inv_msg = str(message or f"You are invited to work on '{job_title}' at {job.get('site_address')} on {job.get('work_date')}.").strip()

        cursor.execute('SELECT * FROM job_invitations WHERE job_id = ? AND worker_id = ?', (job_id, worker_id))
        existing = cursor.fetchone()
        if existing and existing.get('status') == 'Pending':
            invite = existing
            invite['duplicate'] = True
        else:
            cursor.execute('''
            INSERT INTO job_invitations (job_id, employer_id, worker_id, message, status, created_at, responded_at)
            VALUES (?, ?, ?, ?, 'Pending', ?, NULL)
            ON CONFLICT(job_id, worker_id) DO UPDATE SET
                employer_id=excluded.employer_id,
                message=excluded.message,
                status='Pending',
                responded_at=NULL
            ''', (job_id, employer_id or job.get('employer_id') or '', worker_id, inv_msg, now_ts))
            cursor.execute('SELECT * FROM job_invitations WHERE job_id = ? AND worker_id = ?', (job_id, worker_id))
            invite = cursor.fetchone()
            invite['duplicate'] = False

            _insert_notification(
                conn, cursor,
                'worker', worker_id,
                f"Job Invitation: {job_title}",
                inv_msg,
                notif_type='job_invitation',
                job_id=job_id,
                related_type='invitation',
                related_id=invite['id'],
                dedup_key=f"invite:{job_id}:{worker_id}:{invite['id']}"
            )
            if worker.get('sms_notifications_consent') or worker.get('whatsapp_notifications_consent'):
                ext_targets.append({
                    'mobile': worker.get('mobile'),
                    'title': f"Job Invitation: {job_title}",
                    'message': inv_msg,
                    'sms_notifications_consent': bool(worker.get('sms_notifications_consent')),
                    'whatsapp_notifications_consent': bool(worker.get('whatsapp_notifications_consent')),
                })

    _dispatch_consented_external_for_targets(ext_targets)
    return invite


def get_worker_invitations(worker_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT inv.*, COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               j.work_type, j.work_date, j.working_hours, j.start_time, j.daily_wage,
               j.site_address, j.district, j.status AS job_status,
               j.latitude AS job_lat, j.longitude AS job_lng,
               w.latitude AS worker_lat, w.longitude AS worker_lng,
               e.name AS employer_name, e.company AS employer_company
        FROM job_invitations inv
        JOIN jobs j ON inv.job_id = j.id
        JOIN workers w ON inv.worker_id = w.id
        LEFT JOIN employers e ON COALESCE(inv.employer_id, j.employer_id, j.admin_id) = e.id
        WHERE inv.worker_id = ?
        ORDER BY inv.created_at DESC, inv.id DESC
        ''', (worker_id,))
        rows = cursor.fetchall()
        for r in rows:
            r['distance_km'] = geocoding_service.haversine_km(
                r.get('worker_lat'), r.get('worker_lng'), r.get('job_lat'), r.get('job_lng')
            )
            for priv in ('job_lat', 'job_lng', 'worker_lat', 'worker_lng'):
                r.pop(priv, None)
        return rows


def respond_to_job_invitation(invite_id: int, worker_id: str, decision: str) -> dict:
    if decision not in ('Accepted', 'Declined'):
        raise ValueError("Decision must be 'Accepted' or 'Declined'.")

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    ext_targets = []
    updated_inv = None
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM job_invitations WHERE id = ?', (invite_id,))
        inv = cursor.fetchone()
        if not inv:
            raise LookupError('Invitation not found')
        if inv['worker_id'] != worker_id:
            raise PermissionError('You can only respond to your own job invitations.')
        if inv['status'] != 'Pending':
            raise ValueError(f"Invitation is already '{inv['status']}'.")

        cursor.execute('SELECT * FROM jobs WHERE id = ?', (inv['job_id'],))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Associated job not found')

        cursor.execute('SELECT id, name, latitude, longitude FROM workers WHERE id = ?', (worker_id,))
        worker = cursor.fetchone()
        job_title = job.get('job_title') or job.get('work_type') or 'Job'

        if decision == 'Accepted':
            if job.get('status') in ('closed', 'completed'):
                raise ValueError('This job is no longer open.')
            cursor.execute(
                "SELECT COUNT(*) AS cnt FROM applications WHERE job_id = ? AND status IN ('Accepted', 'Confirmed') AND worker_id != ?",
                (job['id'], worker_id)
            )
            accepted_count = cursor.fetchone()['cnt']
            cap = int(job.get('worker_count') or 1)
            if accepted_count >= cap:
                raise ValueError(f"CAPACITY_EXCEEDED: All {cap} worker positions for '{job_title}' are already filled.")

            dist_km = geocoding_service.haversine_km(
                worker.get('latitude') if worker else None,
                worker.get('longitude') if worker else None,
                job.get('latitude'), job.get('longitude')
            )
            agreed_w = parse_wage_amount(job.get('daily_wage')) or None
            cursor.execute('''
            INSERT INTO applications (job_id, worker_id, distance_km, status, reviewed_at, agreed_daily_wage)
            VALUES (?, ?, ?, 'Accepted', ?, ?)
            ON CONFLICT(job_id, worker_id) DO UPDATE SET
                status='Accepted',
                distance_km=COALESCE(applications.distance_km, excluded.distance_km),
                reviewed_at=excluded.reviewed_at,
                agreed_daily_wage=COALESCE(applications.agreed_daily_wage, excluded.agreed_daily_wage)
            ''', (job['id'], worker_id, dist_km, now_ts, agreed_w))

        cursor.execute(
            'UPDATE job_invitations SET status = ?, responded_at = ? WHERE id = ?',
            (decision, now_ts, invite_id)
        )

        emp_id = inv.get('employer_id') or job.get('employer_id') or job.get('admin_id') or 'all'
        n_type = 'invitation_accepted' if decision == 'Accepted' else 'invitation_declined'
        title = f"Invitation {decision}: {worker['name'] if worker else worker_id}"
        msg = f"{worker['name'] if worker else 'Worker'} {decision.lower()} your invitation for '{job_title}' ({job.get('work_date')})."
        _insert_notification(
            conn, cursor,
            'admin', emp_id,
            title, msg,
            notif_type=n_type,
            job_id=job['id'],
            related_type='invitation',
            related_id=invite_id,
            dedup_key=f"inv_resp:{invite_id}:{decision}"
        )

        if emp_id and emp_id != 'all':
            cursor.execute('SELECT mobile, sms_notifications_consent, whatsapp_notifications_consent FROM employers WHERE id = ?', (emp_id,))
            emp = cursor.fetchone()
            if emp and (emp.get('sms_notifications_consent') or emp.get('whatsapp_notifications_consent')):
                ext_targets.append({
                    'mobile': emp.get('mobile'),
                    'title': title,
                    'message': msg,
                    'sms_notifications_consent': bool(emp.get('sms_notifications_consent')),
                    'whatsapp_notifications_consent': bool(emp.get('whatsapp_notifications_consent')),
                })

        cursor.execute('SELECT * FROM job_invitations WHERE id = ?', (invite_id,))
        updated_inv = cursor.fetchone()

    _dispatch_consented_external_for_targets(ext_targets)
    return updated_inv


# --- CRYPTOGRAPHIC OTP & RATE LIMITING OPERATIONS ---

OTP_EXPIRY_SECONDS = int(os.environ.get('OTP_EXPIRY_SECONDS', '600'))
OTP_MAX_ATTEMPTS = int(os.environ.get('OTP_MAX_ATTEMPTS', '5'))
MAX_LOGIN_FAILURES = int(os.environ.get('MAX_LOGIN_FAILURES', '5'))
LOGIN_LOCKOUT_SECONDS = int(os.environ.get('LOGIN_LOCKOUT_SECONDS', '900'))


def generate_secure_otp() -> str:
    """Generates a cryptographically random 6-digit OTP."""
    return f"{secrets.randbelow(900000) + 100000}"


def _hash_otp_code(clean_mobile: str, otp: str, purpose: str = 'auth') -> str:
    key = get_secret_key().encode('utf-8')
    msg = f"{clean_mobile}:{purpose}:{str(otp).strip()}".encode('utf-8')
    return hmac.new(key, msg, hashlib.sha256).hexdigest()


def save_otp(mobile: str, otp: str, purpose: str = 'auth', expiry_seconds: int = None):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        ttl = expiry_seconds if expiry_seconds is not None else OTP_EXPIRY_SECONDS
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).strftime('%Y-%m-%d %H:%M:%S')
        otp_digest = _hash_otp_code(clean_mobile, otp, purpose)
        cursor.execute('''
        INSERT INTO otps (mobile, otp, otp_hash, expires_at, attempts, max_attempts, locked_until, purpose)
        VALUES (?, '******', ?, ?, 0, ?, NULL, ?)
        ON CONFLICT(mobile) DO UPDATE SET
            otp='******',
            otp_hash=excluded.otp_hash,
            expires_at=excluded.expires_at,
            attempts=0,
            max_attempts=excluded.max_attempts,
            locked_until=NULL,
            purpose=excluded.purpose
        ''', (clean_mobile, otp_digest, expires_at, OTP_MAX_ATTEMPTS, purpose))


def verify_otp_detailed(mobile: str, entered_otp: str, purpose: str = 'auth', consume: bool = True) -> dict:
    """Verifies a hashed OTP enforcing expiry, purpose, single-use consumption, and max attempts."""
    code = str(entered_otp or '').strip()
    if not code.isdigit() or len(code) != 6:
        return {'valid': False, 'reason': 'invalid_format'}

    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        now_dt = datetime.now(timezone.utc)
        now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute('SELECT otp_hash, expires_at, attempts, max_attempts, locked_until, purpose FROM otps WHERE mobile = ?', (clean_mobile,))
        row = cursor.fetchone()
        if not row:
            return {'valid': False, 'reason': 'not_found'}

        if row.get('purpose') and row['purpose'] != purpose:
            return {'valid': False, 'reason': 'wrong_purpose'}

        if row.get('locked_until') and row['locked_until'] > now_str:
            return {'valid': False, 'reason': 'locked'}

        max_att = int(row.get('max_attempts') or OTP_MAX_ATTEMPTS)
        attempts = int(row.get('attempts') or 0)
        if attempts >= max_att:
            return {'valid': False, 'reason': 'max_attempts'}

        if not row.get('expires_at') or row['expires_at'] < now_str:
            cursor.execute('DELETE FROM otps WHERE mobile = ?', (clean_mobile,))
            return {'valid': False, 'reason': 'expired'}

        expected_hash = row.get('otp_hash') or ''
        candidate_hash = _hash_otp_code(clean_mobile, code, purpose)
        if expected_hash and hmac.compare_digest(candidate_hash, expected_hash):
            if consume:
                cursor.execute('DELETE FROM otps WHERE mobile = ?', (clean_mobile,))
            return {'valid': True, 'reason': 'ok'}

        new_attempts = attempts + 1
        lock_until = None
        if new_attempts >= max_att:
            lock_until = (now_dt + timedelta(minutes=15)).strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute(
            'UPDATE otps SET attempts = ?, locked_until = ? WHERE mobile = ?',
            (new_attempts, lock_until, clean_mobile)
        )
        return {'valid': False, 'reason': 'max_attempts' if new_attempts >= max_att else 'invalid'}


def verify_otp(mobile: str, entered_otp: str, purpose: str = 'auth', consume: bool = True) -> bool:
    return verify_otp_detailed(mobile, entered_otp, purpose=purpose, consume=consume)['valid']


def mark_phone_verified(role: str, mobile: str):
    clean_mobile = normalize_mobile(mobile)
    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        if role == 'worker':
            cursor.execute(
                'UPDATE workers SET phone_verified = 1, phone_verified_at = ? WHERE mobile = ?',
                (now_str, clean_mobile)
            )
        elif role in ('employer', 'admin'):
            for tbl in ('admins', 'employers'):
                cursor.execute(
                    f'UPDATE {tbl} SET phone_verified = 1, phone_verified_at = ? WHERE mobile = ?',
                    (now_str, clean_mobile)
                )
        elif role == 'platform_admin':
            cursor.execute(
                'UPDATE platform_admins SET phone_verified = 1 WHERE mobile = ?',
                (clean_mobile,)
            )


def check_rate_limit(bucket_key: str, max_requests: int, window_seconds: int, lockout_seconds: int = 0) -> tuple[bool, int]:
    """DB-backed rate limiter safe across workers/restarts. Returns (allowed, retry_after_seconds)."""
    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT attempts, window_start, locked_until FROM rate_limits WHERE bucket_key = ?', (bucket_key,))
        row = cursor.fetchone()
        if row:
            if row.get('locked_until') and row['locked_until'] > now_str:
                lock_dt = datetime.strptime(row['locked_until'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
                return False, max(1, int((lock_dt - now_dt).total_seconds()))

            win_dt = datetime.strptime(row['window_start'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
            elapsed = (now_dt - win_dt).total_seconds()
            if elapsed < window_seconds:
                new_count = int(row['attempts']) + 1
                if new_count > max_requests:
                    lock_str = (now_dt + timedelta(seconds=lockout_seconds)).strftime('%Y-%m-%d %H:%M:%S') if lockout_seconds else None
                    if lock_str:
                        cursor.execute(
                            'UPDATE rate_limits SET attempts = ?, locked_until = ? WHERE bucket_key = ?',
                            (new_count, lock_str, bucket_key)
                        )
                        return False, lockout_seconds
                    return False, max(1, int(window_seconds - elapsed))
                cursor.execute('UPDATE rate_limits SET attempts = ? WHERE bucket_key = ?', (new_count, bucket_key))
                return True, 0

        cursor.execute('''
        INSERT INTO rate_limits (bucket_key, attempts, window_start, locked_until)
        VALUES (?, 1, ?, NULL)
        ON CONFLICT(bucket_key) DO UPDATE SET
            attempts=1,
            window_start=excluded.window_start,
            locked_until=NULL
        ''', (bucket_key, now_str))
        return True, 0


def reset_rate_limit(bucket_key: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('DELETE FROM rate_limits WHERE bucket_key = ?', (bucket_key,))


# --- SERVER-MANAGED SESSION OPERATIONS ---

def _hash_session_token(raw_token: str) -> str:
    key = get_secret_key().encode('utf-8')
    return hmac.new(key, str(raw_token).encode('utf-8'), hashlib.sha256).hexdigest()


def create_session(role: str, user_id: str, mobile: str = None, ip_address: str = '', user_agent: str = '', ttl_hours: int = None) -> dict:
    if ttl_hours is None:
        ttl_hours = int(os.environ.get('PLATFORM_ADMIN_SESSION_HOURS', '4')) if role == 'platform_admin' else int(os.environ.get('SESSION_TTL_HOURS', '12'))
    raw_token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(24)
    token_hash = _hash_session_token(raw_token)
    now_dt = datetime.now(timezone.utc)
    now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')
    exp_str = (now_dt + timedelta(hours=ttl_hours)).strftime('%Y-%m-%d %H:%M:%S')
    clean_mobile = normalize_mobile(mobile) if mobile else None

    with db_transaction() as (conn, cursor):
        cursor.execute('''
        INSERT INTO auth_sessions (token_hash, role, user_id, mobile, csrf_token, ip_address, user_agent, expires_at, revoked, last_seen_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
        ''', (token_hash, role, user_id, clean_mobile, csrf_token, (ip_address or '')[:64], (user_agent or '')[:200], exp_str, now_str))

    return {
        'token': raw_token,
        'csrf_token': csrf_token,
        'role': role,
        'user_id': user_id,
        'mobile': clean_mobile,
        'expires_at': exp_str
    }


def get_session_by_token(raw_token: str):
    if not raw_token:
        return None
    token_hash = _hash_session_token(raw_token)
    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT * FROM auth_sessions
        WHERE token_hash = ? AND revoked = 0 AND expires_at >= ?
        ''', (token_hash, now_str))
        sess = cursor.fetchone()
        if not sess:
            return None
        cursor.execute('UPDATE auth_sessions SET last_seen_at = ? WHERE token_hash = ?', (now_str, token_hash))
        return sess


def update_session_user_id(raw_token: str, new_user_id: str):
    if not raw_token or not new_user_id:
        return
    token_hash = _hash_session_token(raw_token)
    with db_transaction() as (conn, cursor):
        cursor.execute('UPDATE auth_sessions SET user_id = ? WHERE token_hash = ?', (new_user_id, token_hash))


def revoke_session(raw_token: str):
    if not raw_token:
        return
    token_hash = _hash_session_token(raw_token)
    with db_transaction() as (conn, cursor):
        cursor.execute('UPDATE auth_sessions SET revoked = 1 WHERE token_hash = ?', (token_hash,))


def revoke_user_sessions(role: str, user_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('UPDATE auth_sessions SET revoked = 1 WHERE role = ? AND user_id = ?', (role, user_id))


# --- EMPLOYER & ADMIN OPERATIONS ---

def get_admin_by_mobile(mobile: str):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        cursor.execute('SELECT * FROM admins WHERE mobile = ?', (clean_mobile,))
        return cursor.fetchone()


def get_employer_by_mobile(mobile: str):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        cursor.execute('SELECT * FROM employers WHERE mobile = ?', (clean_mobile,))
        return cursor.fetchone()


def get_job_by_id(job_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        return cursor.fetchone()


def _record_account_failure(table: str, mobile: str) -> int:
    clean_mobile = normalize_mobile(mobile)
    now_dt = datetime.now(timezone.utc)
    lock_str = None
    with db_transaction() as (conn, cursor):
        cursor.execute(f'SELECT failed_login_attempts FROM {table} WHERE mobile = ?', (clean_mobile,))
        row = cursor.fetchone()
        if not row:
            return 0
        fails = int(row.get('failed_login_attempts') or 0) + 1
        if fails >= MAX_LOGIN_FAILURES:
            lock_str = (now_dt + timedelta(seconds=LOGIN_LOCKOUT_SECONDS)).strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute(
            f'UPDATE {table} SET failed_login_attempts = ?, locked_until = ? WHERE mobile = ?',
            (fails, lock_str, clean_mobile)
        )
        return fails


def _clear_account_failures(table: str, mobile: str):
    clean_mobile = normalize_mobile(mobile)
    with db_transaction() as (conn, cursor):
        cursor.execute(
            f'UPDATE {table} SET failed_login_attempts = 0, locked_until = NULL WHERE mobile = ?',
            (clean_mobile,)
        )


def create_admin(name: str, mobile: str, password: str, company: str, gst: str = '', region: str = '', phone_verified: bool = False):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        cursor.execute('SELECT id, phone_verified FROM admins WHERE mobile = ?', (clean_mobile,))
        existing = cursor.fetchone()
        admin_id = (existing['id'] if existing else None) or f"ADM-{secrets.randbelow(900) + 100}"
        pwd_hash = hash_password(password)
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        pv = 1 if (phone_verified or (existing and existing.get('phone_verified'))) else 0
        pv_at = now_ts if phone_verified else None

        cursor.execute('''
        INSERT INTO admins (id, name, mobile, password_hash, company, gst, region, phone_verified, phone_verified_at, password_updated_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mobile) DO UPDATE SET
            name=excluded.name,
            password_hash=excluded.password_hash,
            company=excluded.company,
            gst=excluded.gst,
            region=excluded.region,
            phone_verified=CASE WHEN excluded.phone_verified = 1 THEN 1 ELSE admins.phone_verified END,
            phone_verified_at=COALESCE(excluded.phone_verified_at, admins.phone_verified_at),
            password_updated_at=excluded.password_updated_at,
            failed_login_attempts=0,
            locked_until=NULL,
            updated_at=excluded.updated_at
        ''', (admin_id, name.strip(), clean_mobile, pwd_hash, company.strip(), gst.strip(), region.strip(), pv, pv_at, now_ts, now_ts))

        cursor.execute('''
        INSERT INTO employers (id, name, mobile, password_hash, company, gst, region, phone_verified, phone_verified_at, password_updated_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mobile) DO UPDATE SET
            name=excluded.name,
            password_hash=excluded.password_hash,
            company=excluded.company,
            gst=excluded.gst,
            region=excluded.region,
            phone_verified=CASE WHEN excluded.phone_verified = 1 THEN 1 ELSE employers.phone_verified END,
            phone_verified_at=COALESCE(excluded.phone_verified_at, employers.phone_verified_at),
            password_updated_at=excluded.password_updated_at,
            failed_login_attempts=0,
            locked_until=NULL,
            updated_at=excluded.updated_at
        ''', (admin_id, name.strip(), clean_mobile, pwd_hash, company.strip(), gst.strip(), region.strip(), pv, pv_at, now_ts, now_ts))

        cursor.execute('SELECT * FROM employers WHERE mobile = ?', (clean_mobile,))
        return cursor.fetchone()


def create_employer(name: str, mobile: str, password: str, company: str = '', gst: str = '', region: str = '', phone_verified: bool = False):
    return create_admin(name, mobile, password, company, gst, region, phone_verified=phone_verified)


def authenticate_employer(mobile: str, password: str) -> dict:
    clean_mobile = normalize_mobile(mobile)
    emp = get_employer_by_mobile(clean_mobile) or get_admin_by_mobile(clean_mobile)
    if not emp:
        return {'success': False, 'error': 'Invalid mobile number or password', 'status_code': 401}

    if emp.get('is_active') is not None and int(emp.get('is_active')) == 0:
        reason = emp.get('suspended_reason') or 'Suspended by Platform Administrator.'
        return {'success': False, 'error': f"Account suspended: {reason}", 'status_code': 403, 'suspended': True}

    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    if emp.get('locked_until') and emp['locked_until'] > now_str:
        return {'success': False, 'error': 'Account temporarily locked due to too many failed attempts. Try again later or reset password.', 'status_code': 423}

    ok, needs_rehash = verify_password(password, emp.get('password_hash', ''))
    if not ok:
        fails = _record_account_failure('employers', clean_mobile)
        _record_account_failure('admins', clean_mobile)
        if fails >= MAX_LOGIN_FAILURES:
            return {'success': False, 'error': 'Too many failed login attempts. Account locked for 15 minutes.', 'status_code': 423}
        return {'success': False, 'error': 'Invalid mobile number or password', 'status_code': 401}

    _clear_account_failures('employers', clean_mobile)
    _clear_account_failures('admins', clean_mobile)
    if needs_rehash:
        new_hash = hash_password(password)
        with db_transaction() as (conn, cursor):
            cursor.execute('UPDATE employers SET password_hash = ?, password_updated_at = ? WHERE mobile = ?', (new_hash, now_str, clean_mobile))
            cursor.execute('UPDATE admins SET password_hash = ?, password_updated_at = ? WHERE mobile = ?', (new_hash, now_str, clean_mobile))

    return {'success': True, 'user': sanitize_account(emp)}


def is_account_active(role: str, user_id: str = None, mobile: str = None) -> tuple:
    """Checks whether an authenticated worker, employer, or platform_admin account is active (not suspended)."""
    clean_mobile = normalize_mobile(mobile) if mobile else None
    with db_transaction() as (conn, cursor):
        row = None
        if role == 'worker':
            if user_id and not str(user_id).startswith('PENDING-'):
                cursor.execute('SELECT is_active, suspended_reason FROM workers WHERE id = ?', (user_id,))
                row = cursor.fetchone()
            if not row and clean_mobile:
                cursor.execute('SELECT is_active, suspended_reason FROM workers WHERE mobile = ?', (clean_mobile,))
                row = cursor.fetchone()
        elif role in ('employer', 'admin'):
            if user_id and not str(user_id).startswith('ONBOARD-'):
                cursor.execute('SELECT is_active, suspended_reason FROM employers WHERE id = ?', (user_id,))
                row = cursor.fetchone() or None
            if not row and clean_mobile:
                cursor.execute('SELECT is_active, suspended_reason FROM employers WHERE mobile = ?', (clean_mobile,))
                row = cursor.fetchone() or None
            if not row and clean_mobile:
                cursor.execute('SELECT is_active, suspended_reason FROM admins WHERE mobile = ?', (clean_mobile,))
                row = cursor.fetchone()
        elif role == 'platform_admin':
            cursor.execute('SELECT is_active FROM platform_admins WHERE id = ?', (user_id,))
            row = cursor.fetchone()
            if not row or int(row.get('is_active') if row.get('is_active') is not None else 1) == 0:
                return False, 'Platform administrator account is inactive.'
            return True, ''

        if not row:
            return True, ''
        if row.get('is_active') is not None and int(row.get('is_active')) == 0:
            return False, row.get('suspended_reason') or 'Account suspended by Platform Administrator.'
        return True, ''


def get_employers(query: str = None) -> list:
    """Returns sanitized employer accounts for platform administration overview."""
    with db_transaction() as (conn, cursor):
        like_op = 'ILIKE' if conn.use_pg else 'LIKE'
        sql = 'SELECT * FROM employers WHERE 1=1'
        params = []
        if query:
            sql += f" AND (name {like_op} ? OR COALESCE(company, '') {like_op} ? OR mobile {like_op} ? OR COALESCE(region, '') {like_op} ?)"
            qpat = f"%{query}%"
            params.extend([qpat, qpat, qpat, qpat])
        sql += ' ORDER BY created_at DESC'
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        out = []
        for r in rows:
            clean = sanitize_account(r)
            clean['is_active'] = 1 if clean.get('is_active') is None else int(clean.get('is_active'))
            out.append(clean)
        return out


def authenticate_platform_admin(mobile: str, password: str) -> dict:
    clean_mobile = normalize_mobile(mobile)
    pa = get_platform_admin_by_mobile(clean_mobile)
    if not pa or not pa.get('is_active', 1):
        return {'success': False, 'error': 'Invalid administrator credentials', 'status_code': 401}

    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    if pa.get('locked_until') and pa['locked_until'] > now_str:
        return {'success': False, 'error': 'Administrator account temporarily locked. Try again later.', 'status_code': 423}

    ok, needs_rehash = verify_password(password, pa.get('password_hash', ''))
    if not ok:
        fails = _record_account_failure('platform_admins', clean_mobile)
        if fails >= MAX_LOGIN_FAILURES:
            return {'success': False, 'error': 'Too many failed attempts. Administrator account locked for 15 minutes.', 'status_code': 423}
        return {'success': False, 'error': 'Invalid administrator credentials', 'status_code': 401}

    _clear_account_failures('platform_admins', clean_mobile)
    if needs_rehash:
        new_hash = hash_password(password)
        with db_transaction() as (conn, cursor):
            cursor.execute('UPDATE platform_admins SET password_hash = ?, password_updated_at = ? WHERE mobile = ?', (new_hash, now_str, clean_mobile))

    return {'success': True, 'user': sanitize_account(pa)}


def reset_account_password(role: str, mobile: str, new_password: str) -> bool:
    clean_mobile = normalize_mobile(mobile)
    new_hash = hash_password(new_password)
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    user_id = None

    with db_transaction() as (conn, cursor):
        if role in ('employer', 'admin'):
            cursor.execute('SELECT id FROM employers WHERE mobile = ?', (clean_mobile,))
            row = cursor.fetchone()
            if not row:
                cursor.execute('SELECT id FROM admins WHERE mobile = ?', (clean_mobile,))
                row = cursor.fetchone()
            if not row:
                return False
            user_id = row['id']
            for tbl in ('employers', 'admins'):
                cursor.execute(f'''
                UPDATE {tbl}
                SET password_hash = ?, password_updated_at = ?, failed_login_attempts = 0, locked_until = NULL, phone_verified = 1
                WHERE mobile = ?
                ''', (new_hash, now_ts, clean_mobile))
            revoke_role = 'employer'
        elif role == 'platform_admin':
            cursor.execute('SELECT id FROM platform_admins WHERE mobile = ?', (clean_mobile,))
            row = cursor.fetchone()
            if not row:
                return False
            user_id = row['id']
            cursor.execute('''
            UPDATE platform_admins
            SET password_hash = ?, password_updated_at = ?, failed_login_attempts = 0, locked_until = NULL, phone_verified = 1
            WHERE mobile = ?
            ''', (new_hash, now_ts, clean_mobile))
            revoke_role = 'platform_admin'
        else:
            return False

    if user_id:
        revoke_user_sessions(revoke_role, user_id)
    return True


def update_admin_profile(mobile: str, data: dict):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        cursor.execute('SELECT * FROM employers WHERE mobile = ?', (clean_mobile,))
        existing = cursor.fetchone() or get_admin_by_mobile(clean_mobile)
        if not existing:
            return None

        name = data.get('name', existing['name'])
        company = data.get('company', existing['company'])
        gst = data.get('gst', existing['gst'])
        region = data.get('region', existing['region'])
        sms_consent = int(bool(data['sms_notifications_consent'])) if 'sms_notifications_consent' in data else int(existing.get('sms_notifications_consent') or 0)
        wa_consent = int(bool(data['whatsapp_notifications_consent'])) if 'whatsapp_notifications_consent' in data else int(existing.get('whatsapp_notifications_consent') or 0)
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

        cursor.execute('''
        UPDATE admins SET name = ?, company = ?, gst = ?, region = ?,
               sms_notifications_consent = ?, whatsapp_notifications_consent = ?, updated_at = ?
        WHERE mobile = ?
        ''', (name, company, gst, region, sms_consent, wa_consent, now_ts, clean_mobile))

        cursor.execute('''
        UPDATE employers SET name = ?, company = ?, gst = ?, region = ?,
               sms_notifications_consent = ?, whatsapp_notifications_consent = ?, updated_at = ?
        WHERE mobile = ?
        ''', (name, company, gst, region, sms_consent, wa_consent, now_ts, clean_mobile))

        cursor.execute('SELECT * FROM employers WHERE mobile = ?', (clean_mobile,))
        return cursor.fetchone()


def count_platform_admins() -> int:
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT COUNT(*) AS count FROM platform_admins')
        return int((cursor.fetchone() or {}).get('count') or 0)


def create_platform_admin(name: str, mobile: str, password: str, email: str = None, role: str = 'super_admin'):
    clean_mobile = normalize_mobile(mobile)
    if len(clean_mobile) != 10 or not clean_mobile.isdigit():
        raise ValueError('A valid 10-digit mobile number is required.')
    clean_name = str(name or '').strip()
    if not clean_name:
        raise ValueError('Administrator full name is required.')
    pwd_ok, pwd_err = validate_password_strength(password)
    if not pwd_ok:
        raise ValueError(pwd_err)

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT id FROM platform_admins WHERE mobile = ?', (clean_mobile,))
        existing = cursor.fetchone()
        pa_id = (existing['id'] if existing else None) or f"PA-{secrets.randbelow(9000) + 1000}"
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute('''
        INSERT INTO platform_admins (id, name, email, mobile, password_hash, role, password_updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(mobile) DO UPDATE SET
            name=excluded.name,
            email=excluded.email,
            password_hash=excluded.password_hash,
            role=excluded.role,
            password_updated_at=excluded.password_updated_at,
            failed_login_attempts=0,
            locked_until=NULL
        ''', (pa_id, clean_name, email.strip() if email else None, clean_mobile, hash_password(password), role, now_ts))
        cursor.execute('SELECT * FROM platform_admins WHERE mobile = ?', (clean_mobile,))
        return sanitize_account(cursor.fetchone())


def setup_initial_platform_admin(name: str, mobile: str, password: str, email: str = None, ip_address: str = '') -> dict:
    """Secure one-time initial Platform Administrator setup. Fails once any admin exists."""
    clean_mobile = normalize_mobile(mobile)
    if len(clean_mobile) != 10 or not clean_mobile.isdigit():
        raise ValueError('A valid 10-digit mobile number is required.')
    clean_name = str(name or '').strip()
    if not clean_name:
        raise ValueError('Administrator full name is required.')
    pwd_ok, pwd_err = validate_password_strength(password)
    if not pwd_ok:
        raise ValueError(pwd_err)

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT COUNT(*) AS count FROM platform_admins')
        existing_count = int((cursor.fetchone() or {}).get('count') or 0)
        if existing_count > 0:
            raise PermissionError('Initial platform administrator has already been configured. One-time setup is closed.')

        pa_id = f"PA-{secrets.randbelow(9000) + 1000}"
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        cursor.execute('''
        INSERT INTO platform_admins (id, name, email, mobile, password_hash, role, password_updated_at)
        VALUES (?, ?, ?, ?, ?, 'super_admin', ?)
        ''', (pa_id, clean_name, email.strip() if email else None, clean_mobile, hash_password(password), now_ts))

        _insert_audit_log_tx(
            cursor, 'platform_admin', pa_id,
            'initial_admin_setup', 'platform_admin', pa_id,
            reason='One-time platform administrator bootstrap',
            details={'mobile_masked': mask_mobile(clean_mobile)},
            ip_address=ip_address
        )
        cursor.execute('SELECT * FROM platform_admins WHERE id = ?', (pa_id,))
        return sanitize_account(cursor.fetchone())


def get_platform_admin_by_mobile(mobile: str):
    with db_transaction() as (conn, cursor):
        clean_mobile = normalize_mobile(mobile)
        cursor.execute('SELECT * FROM platform_admins WHERE mobile = ?', (clean_mobile,))
        return cursor.fetchone()


def get_platform_admin_by_id(pa_id: str):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM platform_admins WHERE id = ?', (pa_id,))
        return cursor.fetchone()


# --- MESSAGES (PRIVATE CHAT), ATTENDANCE (DIGITAL CHECK-IN/QR), WAGES, PAYMENTS, REVIEWS, COMPLAINTS ---

def _normalize_chat_role(role: str) -> str:
    r = str(role or '').strip().lower()
    if r == 'admin':
        return 'employer'
    return r


def _lookup_chat_actor(cursor, actor_type: str, actor_id: str):
    atype = _normalize_chat_role(actor_type)
    if not actor_id:
        return None
    if atype == 'worker':
        cursor.execute('SELECT id, name, primary_category, status FROM workers WHERE id = ?', (actor_id,))
        row = cursor.fetchone()
        if row:
            return {'type': 'worker', 'id': row['id'], 'name': row['name'], 'subtitle': row.get('primary_category') or 'Worker'}
    elif atype == 'employer':
        cursor.execute('SELECT id, name, company, region FROM employers WHERE id = ?', (actor_id,))
        row = cursor.fetchone()
        if not row:
            cursor.execute('SELECT id, name, company, region FROM admins WHERE id = ?', (actor_id,))
            row = cursor.fetchone()
        if row:
            return {'type': 'employer', 'id': row['id'], 'name': row['name'], 'subtitle': row.get('company') or row.get('region') or 'Employer'}
    elif atype == 'platform_admin':
        cursor.execute('SELECT id, name, role FROM platform_admins WHERE id = ?', (actor_id,))
        row = cursor.fetchone()
        if row:
            return {'type': 'platform_admin', 'id': row['id'], 'name': row['name'], 'subtitle': 'Platform Admin'}
    return None


def _authorize_chat_pair(cursor, sender_type: str, sender_id: str, receiver_type: str, receiver_id: str, job_id: str = None):
    s_type = _normalize_chat_role(sender_type)
    r_type = _normalize_chat_role(receiver_type)
    if s_type == r_type and str(sender_id) == str(receiver_id):
        raise ValueError('Cannot send a message to yourself.')

    sender = _lookup_chat_actor(cursor, s_type, sender_id)
    receiver = _lookup_chat_actor(cursor, r_type, receiver_id)
    if not sender or not receiver:
        raise ValueError('Chat participant account not found.')

    if 'platform_admin' not in (s_type, r_type) and {s_type, r_type} != {'worker', 'employer'}:
        raise PermissionError('Direct private chat is only permitted between workers and employers.')

    job_row = None
    if job_id:
        cursor.execute('SELECT id, job_title, work_type, employer_id, admin_id FROM jobs WHERE id = ?', (job_id,))
        job_row = cursor.fetchone()
        if not job_row:
            raise ValueError('Referenced job not found.')
        emp_in_pair = sender_id if s_type == 'employer' else (receiver_id if r_type == 'employer' else None)
        if emp_in_pair and emp_in_pair not in (job_row.get('employer_id'), job_row.get('admin_id')):
            raise PermissionError('Referenced job does not belong to that employer.')

    # Workers can initiate or reply to employers with whom they share a job application, invitation,
    # an existing conversation thread, or an explicit valid job belonging to that employer.
    if s_type == 'worker' and r_type == 'employer':
        allowed = False
        if job_row:
            allowed = True
        if not allowed:
            cursor.execute('''
            SELECT 1 FROM applications a JOIN jobs j ON a.job_id = j.id
            WHERE a.worker_id = ? AND (j.employer_id = ? OR j.admin_id = ?) LIMIT 1
            ''', (sender_id, receiver_id, receiver_id))
            allowed = bool(cursor.fetchone())
        if not allowed:
            cursor.execute('''
            SELECT 1 FROM job_invitations WHERE worker_id = ? AND employer_id = ? LIMIT 1
            ''', (sender_id, receiver_id))
            allowed = bool(cursor.fetchone())
        if not allowed:
            cursor.execute('''
            SELECT 1 FROM messages
            WHERE ((sender_type = 'employer' AND sender_id = ? AND receiver_type = 'worker' AND receiver_id = ?)
                OR (sender_type = 'worker' AND sender_id = ? AND receiver_type = 'employer' AND receiver_id = ?))
            LIMIT 1
            ''', (receiver_id, sender_id, sender_id, receiver_id))
            allowed = bool(cursor.fetchone())
        if not allowed:
            raise PermissionError('You can only message employers connected to your jobs, applications, or invitations.')

    return sender, receiver, job_row


def send_message(sender_type: str, sender_id: str, receiver_type: str, receiver_id: str, body: str, job_id: str = None):
    clean_body = str(body or '').strip()
    if not clean_body:
        raise ValueError('Message body cannot be empty.')
    s_type = _normalize_chat_role(sender_type)
    r_type = _normalize_chat_role(receiver_type)
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    with db_transaction() as (conn, cursor):
        sender, receiver, job_row = _authorize_chat_pair(cursor, s_type, sender_id, r_type, receiver_id, job_id=job_id)
        cursor.execute('''
        INSERT INTO messages (sender_type, sender_id, receiver_type, receiver_id, job_id, body, is_read, created_at)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        ''', (s_type, sender_id, r_type, receiver_id, job_id or None, clean_body, now_ts))
        cursor.execute(
            'SELECT * FROM messages WHERE sender_type = ? AND sender_id = ? AND receiver_type = ? AND receiver_id = ? ORDER BY id DESC LIMIT 1',
            (s_type, sender_id, r_type, receiver_id)
        )
        msg = cursor.fetchone()
        if msg:
            msg['sender_name'] = sender['name']
            msg['receiver_name'] = receiver['name']
            msg['job_title'] = (job_row.get('job_title') or job_row.get('work_type')) if job_row else None
            if hasattr(conn, '_after_commit_chat'):
                conn._after_commit_chat.append({'event': 'chat_message', 'message': dict(msg)})
        return msg


def get_messages(user_type: str, user_id: str):
    u_type = _normalize_chat_role(user_type)
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT * FROM messages
        WHERE (sender_type = ? AND sender_id = ?) OR (receiver_type = ? AND receiver_id = ?)
        ORDER BY id DESC LIMIT 100
        ''', (u_type, user_id, u_type, user_id))
        return cursor.fetchall()


def get_chat_threads(user_type: str, user_id: str) -> list:
    """Returns authorized conversation threads and eligible job contacts for user_id with unread counts."""
    u_type = _normalize_chat_role(user_type)
    with db_transaction() as (conn, cursor):
        threads = {}

        def _ensure_partner(p_type: str, p_id: str, job_id: str = None, job_title: str = None):
            key = f"{p_type}:{p_id}"
            if key not in threads:
                actor = _lookup_chat_actor(cursor, p_type, p_id)
                if not actor:
                    return None
                threads[key] = {
                    'partner_type': p_type,
                    'partner_id': p_id,
                    'partner_name': actor['name'],
                    'partner_subtitle': actor['subtitle'],
                    'job_id': job_id,
                    'job_title': job_title,
                    'last_message': '',
                    'last_message_at': None,
                    'last_message_id': 0,
                    'unread_count': 0,
                }
            elif job_id and not threads[key].get('job_id'):
                threads[key]['job_id'] = job_id
                threads[key]['job_title'] = job_title
            return threads[key]

        cursor.execute('''
        SELECT m.*, j.job_title, j.work_type
        FROM messages m
        LEFT JOIN jobs j ON m.job_id = j.id
        WHERE (m.sender_type = ? AND m.sender_id = ?) OR (m.receiver_type = ? AND m.receiver_id = ?)
        ORDER BY m.id DESC
        ''', (u_type, user_id, u_type, user_id))
        for m in cursor.fetchall():
            if m['sender_type'] == u_type and m['sender_id'] == user_id:
                p_type, p_id = _normalize_chat_role(m['receiver_type']), m['receiver_id']
                incoming = False
            else:
                p_type, p_id = _normalize_chat_role(m['sender_type']), m['sender_id']
                incoming = True
            t = _ensure_partner(p_type, p_id, m.get('job_id'), m.get('job_title') or m.get('work_type'))
            if not t:
                continue
            if int(m['id']) > t['last_message_id']:
                t['last_message_id'] = int(m['id'])
                t['last_message'] = m['body']
                t['last_message_at'] = m['created_at']
            if incoming and not m.get('is_read'):
                t['unread_count'] += 1

        # Include connected worker<->employer pairs from applications/invitations so chat starts in 1 click
        if u_type == 'worker':
            cursor.execute('''
            SELECT DISTINCT COALESCE(j.employer_id, j.admin_id) AS emp_id, j.id AS job_id, COALESCE(j.job_title, j.work_type) AS jtitle
            FROM applications a JOIN jobs j ON a.job_id = j.id
            WHERE a.worker_id = ? AND a.status IN ('Applied', 'Pending', 'Accepted', 'Confirmed', 'Completed')
            ORDER BY a.id DESC
            ''', (user_id,))
            for r in cursor.fetchall():
                if r.get('emp_id'):
                    _ensure_partner('employer', r['emp_id'], r['job_id'], r['jtitle'])
            cursor.execute('''
            SELECT DISTINCT ji.employer_id AS emp_id, ji.job_id, COALESCE(j.job_title, j.work_type) AS jtitle
            FROM job_invitations ji JOIN jobs j ON ji.job_id = j.id
            WHERE ji.worker_id = ?
            ''', (user_id,))
            for r in cursor.fetchall():
                if r.get('emp_id'):
                    _ensure_partner('employer', r['emp_id'], r['job_id'], r['jtitle'])
        elif u_type == 'employer':
            cursor.execute('''
            SELECT DISTINCT a.worker_id, j.id AS job_id, COALESCE(j.job_title, j.work_type) AS jtitle
            FROM applications a JOIN jobs j ON a.job_id = j.id
            WHERE (j.employer_id = ? OR j.admin_id = ?) AND a.status IN ('Applied', 'Pending', 'Accepted', 'Confirmed', 'Completed')
            ORDER BY a.id DESC
            ''', (user_id, user_id))
            for r in cursor.fetchall():
                _ensure_partner('worker', r['worker_id'], r['job_id'], r['jtitle'])
            cursor.execute('''
            SELECT DISTINCT ji.worker_id, ji.job_id, COALESCE(j.job_title, j.work_type) AS jtitle
            FROM job_invitations ji JOIN jobs j ON ji.job_id = j.id
            WHERE ji.employer_id = ?
            ''', (user_id,))
            for r in cursor.fetchall():
                _ensure_partner('worker', r['worker_id'], r['job_id'], r['jtitle'])

        result = list(threads.values())
        result.sort(key=lambda x: (x['unread_count'] > 0, x['last_message_id']), reverse=True)
        return result


def get_conversation_messages(user_type: str, user_id: str, partner_type: str, partner_id: str, job_id: str = None, since_id: int = 0, limit: int = 100) -> list:
    u_type = _normalize_chat_role(user_type)
    p_type = _normalize_chat_role(partner_type)
    with db_transaction() as (conn, cursor):
        _authorize_chat_pair(cursor, u_type, user_id, p_type, partner_id, job_id=job_id)
        sql = '''
        SELECT m.*, j.job_title, j.work_type
        FROM messages m
        LEFT JOIN jobs j ON m.job_id = j.id
        WHERE ((m.sender_type = ? AND m.sender_id = ? AND m.receiver_type = ? AND m.receiver_id = ?)
            OR (m.sender_type = ? AND m.sender_id = ? AND m.receiver_type = ? AND m.receiver_id = ?))
          AND m.id > ?
        '''
        params = [u_type, user_id, p_type, partner_id, p_type, partner_id, u_type, user_id, int(since_id or 0)]
        if job_id:
            sql += ' AND (m.job_id = ? OR m.job_id IS NULL)'
            params.append(job_id)
        sql += ' ORDER BY m.id ASC LIMIT ?'
        params.append(max(1, min(200, int(limit or 100))))
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        for r in rows:
            r['job_title'] = r.get('job_title') or r.get('work_type')
        return rows


def mark_conversation_read(reader_type: str, reader_id: str, partner_type: str, partner_id: str, job_id: str = None) -> dict:
    r_type = _normalize_chat_role(reader_type)
    p_type = _normalize_chat_role(partner_type)
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT id FROM messages
        WHERE sender_type = ? AND sender_id = ? AND receiver_type = ? AND receiver_id = ? AND is_read = 0
        '''
        params = [p_type, partner_id, r_type, reader_id]
        if job_id:
            sql += ' AND (job_id = ? OR job_id IS NULL)'
            params.append(job_id)
        cursor.execute(sql, params)
        ids = [r['id'] for r in cursor.fetchall()]
        if ids:
            upd_sql = '''
            UPDATE messages SET is_read = 1, read_at = ?
            WHERE sender_type = ? AND sender_id = ? AND receiver_type = ? AND receiver_id = ? AND is_read = 0
            '''
            upd_params = [now_ts, p_type, partner_id, r_type, reader_id]
            if job_id:
                upd_sql += ' AND (job_id = ? OR job_id IS NULL)'
                upd_params.append(job_id)
            cursor.execute(upd_sql, upd_params)
            if hasattr(conn, '_after_commit_chat'):
                conn._after_commit_chat.append({
                    'event': 'chat_read',
                    'reader_type': r_type,
                    'reader_id': reader_id,
                    'partner_type': p_type,
                    'partner_id': partner_id,
                    'read_at': now_ts,
                    'message_ids': ids,
                })
        return {'updated_count': len(ids), 'read_at': now_ts if ids else None, 'message_ids': ids}


# --- DIGITAL ATTENDANCE (CHECK-IN / CHECK-OUT, QR, LOCATION CHECK, EMPLOYER APPROVAL) ---

def _hash_qr_secret(raw_secret: str) -> str:
    return hashlib.sha256(str(raw_secret or '').strip().encode('utf-8')).hexdigest()


def _normalize_qr_input(qr_input: str) -> str:
    s = str(qr_input or '').strip().upper()
    if s.startswith('LLATT:'):
        s = s[6:].strip()
    if s.startswith('LL-'):
        s = s[3:].replace('-', '')
    else:
        s = s.replace('-', '')
    return s


def _compute_hours_worked(check_in_at: str, check_out_at: str) -> float:
    if not check_in_at or not check_out_at:
        return 0.0
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            t1 = datetime.strptime(str(check_in_at)[:19], fmt)
            t2 = datetime.strptime(str(check_out_at)[:19], fmt)
            diff_h = max(0.0, (t2 - t1).total_seconds() / 3600.0)
            return round(diff_h, 2)
        except ValueError:
            continue
    return 0.0


def _verify_attendance_gps(job: dict, latitude, longitude, max_site_km: float = 2.0):
    if latitude is None or longitude is None or latitude == '' or longitude == '':
        return None, None, None, 0
    try:
        lat_f = float(latitude)
        lng_f = float(longitude)
    except (TypeError, ValueError):
        return None, None, None, 0
    if not geocoding_service.is_valid_coordinates(lat_f, lng_f):
        return None, None, None, 0
    dist_km = geocoding_service.haversine_km(lat_f, lng_f, job.get('latitude'), job.get('longitude'))
    verified = 1 if (dist_km is not None and dist_km <= max_site_km) else 0
    return lat_f, lng_f, dist_km, verified


def _verify_qr_token_for_job(cursor, job_id: str, work_date: str, qr_input: str):
    norm_code = _normalize_qr_input(qr_input)
    if not norm_code:
        raise ValueError('QR_INVALID: A valid attendance QR token is required.')
    tok_hash = _hash_qr_secret(norm_code)
    cursor.execute('''
    SELECT * FROM attendance_qr_tokens
    WHERE job_id = ? AND token_hash = ? AND is_active = 1
    ORDER BY id DESC LIMIT 1
    ''', (job_id, tok_hash))
    row = cursor.fetchone()
    if not row:
        raise ValueError('QR_INVALID: QR code does not match this job or is inactive.')
    if row.get('work_date') and work_date and row['work_date'] != work_date:
        raise ValueError('QR_INVALID: QR code is issued for a different work date.')
    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    if row.get('expires_at') and row['expires_at'] < now_str:
        raise ValueError('QR_EXPIRED: Attendance QR code has expired. Ask the employer to generate a fresh QR.')
    return row


def create_attendance_qr(job_id: str, employer_id: str, work_date: str = None, ttl_minutes: int = 120, actor_role: str = 'employer') -> dict:
    w_date = (work_date or datetime.now().strftime('%Y-%m-%d')).strip()[:20]
    ttl = max(5, min(720, int(ttl_minutes or 120)))
    raw_hex = secrets.token_hex(6).upper()  # 12 hex chars (48 bits entropy)
    payload = f"LLATT:{raw_hex}"
    short_code = f"LL-{raw_hex[:4]}-{raw_hex[4:8]}-{raw_hex[8:12]}"
    tok_hash = _hash_qr_secret(raw_hex)
    now_dt = datetime.now(timezone.utc)
    expires_at = (now_dt + timedelta(minutes=ttl)).strftime('%Y-%m-%d %H:%M:%S')

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise ValueError('Job not found.')
        if actor_role != 'platform_admin' and employer_id not in (job.get('employer_id'), job.get('admin_id')):
            raise PermissionError('You can only generate attendance QR codes for your own jobs.')

        cursor.execute(
            'UPDATE attendance_qr_tokens SET is_active = 0 WHERE job_id = ? AND work_date = ? AND is_active = 1',
            (job_id, w_date)
        )
        eff_emp = job.get('employer_id') or job.get('admin_id') or employer_id
        cursor.execute('''
        INSERT INTO attendance_qr_tokens (job_id, employer_id, work_date, token_hash, short_code, expires_at, is_active)
        VALUES (?, ?, ?, ?, ?, ?, 1)
        ''', (job_id, eff_emp, w_date, tok_hash, short_code, expires_at))
        cursor.execute('SELECT * FROM attendance_qr_tokens WHERE token_hash = ?', (tok_hash,))
        qr_row = cursor.fetchone()

    qr_svg = qr_service.generate_qr_svg(payload, box_size=210)
    return {
        'id': qr_row['id'],
        'job_id': job_id,
        'job_title': job.get('job_title') or job.get('work_type'),
        'work_date': w_date,
        'qr_payload': payload,
        'short_code': short_code,
        'expires_at': expires_at,
        'ttl_minutes': ttl,
        'qr_svg': qr_svg,
    }


def worker_check_in(
    job_id: str, worker_id: str, work_date: str = None,
    method: str = 'worker_self', qr_token: str = None,
    latitude=None, longitude=None, notes: str = ''
) -> dict:
    w_date = (work_date or datetime.now().strftime('%Y-%m-%d')).strip()[:20]
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    req_method = str(method or 'worker_self').strip().lower()
    if qr_token:
        req_method = 'qr'

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise ValueError('Job not found.')

        cursor.execute('SELECT id, name FROM workers WHERE id = ?', (worker_id,))
        worker = cursor.fetchone()
        if not worker:
            raise ValueError('Worker profile not found.')

        cursor.execute(
            "SELECT id, status FROM applications WHERE job_id = ? AND worker_id = ? AND status IN ('Accepted', 'Confirmed')",
            (job_id, worker_id)
        )
        if not cursor.fetchone():
            raise PermissionError('You must be accepted/hired for this job before checking in.')

        cursor.execute(
            'SELECT * FROM attendance WHERE job_id = ? AND worker_id = ? AND work_date = ?',
            (job_id, worker_id, w_date)
        )
        existing = cursor.fetchone()
        if existing and existing.get('check_in_at'):
            raise ValueError('DUPLICATE_CHECK_IN: Attendance check-in has already been recorded for this job and date.')

        qr_row = None
        if req_method == 'qr':
            qr_row = _verify_qr_token_for_job(cursor, job_id, w_date, qr_token or '')

        lat_f, lng_f, dist_km, loc_verified = _verify_attendance_gps(job, latitude, longitude)

        if existing:
            cursor.execute('''
            UPDATE attendance
            SET check_in_at = ?, check_in_method = ?, check_in_lat = ?, check_in_lng = ?,
                check_in_distance_km = ?, check_in_location_verified = ?,
                qr_token_id = COALESCE(?, qr_token_id), status = 'Checked In',
                approval_status = 'Pending', marked_by = ?, notes = COALESCE(NULLIF(?, ''), notes),
                updated_at = ?
            WHERE id = ?
            ''', (
                now_ts, req_method, lat_f, lng_f, dist_km, loc_verified,
                qr_row['id'] if qr_row else None, worker_id, notes.strip(), now_ts, existing['id']
            ))
        else:
            cursor.execute('''
            INSERT INTO attendance (
                job_id, worker_id, work_date, check_in_at, status, marked_by, notes,
                check_in_method, check_in_lat, check_in_lng, check_in_distance_km,
                check_in_location_verified, approval_status, qr_token_id, updated_at
            )
            VALUES (?, ?, ?, ?, 'Checked In', ?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?)
            ''', (
                job_id, worker_id, w_date, now_ts, worker_id, notes.strip(),
                req_method, lat_f, lng_f, dist_km, loc_verified,
                qr_row['id'] if qr_row else None, now_ts
            ))

        emp_id = job.get('employer_id') or job.get('admin_id') or 'all'
        job_title = job.get('job_title') or job.get('work_type') or 'Job'
        loc_text = f" ({dist_km} km from site)" if dist_km is not None else ""
        _insert_notification(
            conn, cursor,
            'admin', emp_id,
            f"Worker Checked In: {worker['name']}",
            f"{worker['name']} checked in via {req_method.upper()} for '{job_title}' on {w_date}{loc_text}. Awaiting approval.",
            notif_type='attendance_checked_in',
            job_id=job_id,
            related_type='attendance',
            related_id=f"{job_id}:{worker_id}:{w_date}",
            dedup_key=f"att_in:{job_id}:{worker_id}:{w_date}"
        )

        cursor.execute(
            'SELECT * FROM attendance WHERE job_id = ? AND worker_id = ? AND work_date = ?',
            (job_id, worker_id, w_date)
        )
        return cursor.fetchone()


def worker_check_out(
    job_id: str, worker_id: str, work_date: str = None,
    method: str = None, qr_token: str = None,
    latitude=None, longitude=None, notes: str = ''
) -> dict:
    w_date = (work_date or datetime.now().strftime('%Y-%m-%d')).strip()[:20]
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    req_method = str(method or ('qr' if qr_token else 'worker_self')).strip().lower()
    if qr_token:
        req_method = 'qr'

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise ValueError('Job not found.')

        cursor.execute('SELECT id, name FROM workers WHERE id = ?', (worker_id,))
        worker = cursor.fetchone()
        if not worker:
            raise ValueError('Worker profile not found.')

        cursor.execute(
            'SELECT * FROM attendance WHERE job_id = ? AND worker_id = ? AND work_date = ?',
            (job_id, worker_id, w_date)
        )
        existing = cursor.fetchone()
        if not existing or not existing.get('check_in_at'):
            raise ValueError('NO_CHECK_IN: Check in first before checking out for this job and date.')
        if existing.get('check_out_at'):
            raise ValueError('DUPLICATE_CHECK_OUT: Attendance check-out has already been recorded for this date.')

        if req_method == 'qr':
            _verify_qr_token_for_job(cursor, job_id, w_date, qr_token or '')

        lat_f, lng_f, dist_km, loc_verified = _verify_attendance_gps(job, latitude, longitude)
        hours = _compute_hours_worked(existing.get('check_in_at'), now_ts)

        cursor.execute('''
        UPDATE attendance
        SET check_out_at = ?, check_out_method = ?, check_out_lat = ?, check_out_lng = ?,
            check_out_distance_km = ?, check_out_location_verified = ?, hours_worked = ?,
            status = 'Present', notes = CASE WHEN ? != '' THEN COALESCE(notes || ' | ', '') || ? ELSE notes END,
            updated_at = ?
        WHERE id = ?
        ''', (
            now_ts, req_method, lat_f, lng_f, dist_km, loc_verified, hours,
            notes.strip(), notes.strip(), now_ts, existing['id']
        ))

        emp_id = job.get('employer_id') or job.get('admin_id') or 'all'
        job_title = job.get('job_title') or job.get('work_type') or 'Job'
        _insert_notification(
            conn, cursor,
            'admin', emp_id,
            f"Worker Checked Out: {worker['name']}",
            f"{worker['name']} checked out from '{job_title}' ({w_date}) after {hours} hrs.",
            notif_type='attendance_checked_out',
            job_id=job_id,
            related_type='attendance',
            related_id=existing['id'],
            dedup_key=f"att_out:{existing['id']}"
        )

        cursor.execute('SELECT * FROM attendance WHERE id = ?', (existing['id'],))
        return cursor.fetchone()


def decide_attendance(att_id: int, actor_role: str, actor_id: str, decision: str, status: str = None, notes: str = '') -> dict:
    clean_dec = str(decision or '').strip().title()
    if clean_dec not in ('Approved', 'Rejected'):
        raise ValueError("Decision must be 'Approved' or 'Rejected'.")
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT a.*, j.employer_id, j.admin_id, j.job_title, j.work_type
        FROM attendance a
        JOIN jobs j ON a.job_id = j.id
        WHERE a.id = ?
        ''', (att_id,))
        rec = cursor.fetchone()
        if not rec:
            raise ValueError('Attendance record not found.')

        if actor_role != 'platform_admin' and actor_id not in (rec.get('employer_id'), rec.get('admin_id')):
            raise PermissionError('You can only approve or reject attendance for your own jobs.')

        new_status = str(status or '').strip()
        if not new_status:
            new_status = ('Present' if rec.get('status') in ('Checked In', 'Scheduled', None, '') else rec['status']) if clean_dec == 'Approved' else 'Rejected'

        cursor.execute('''
        UPDATE attendance
        SET approval_status = ?, status = ?, approved_by = ?, approved_at = ?, approval_notes = ?, updated_at = ?
        WHERE id = ?
        ''', (clean_dec, new_status, actor_id, now_ts, notes.strip(), now_ts, att_id))

        job_title = rec.get('job_title') or rec.get('work_type') or 'Job'
        _insert_notification(
            conn, cursor,
            'worker', rec['worker_id'],
            f"Attendance {clean_dec}: {job_title}",
            f"Your attendance for '{job_title}' on {rec['work_date']} was {clean_dec.lower()}.",
            notif_type='attendance_approved' if clean_dec == 'Approved' else 'attendance_rejected',
            job_id=rec['job_id'],
            related_type='attendance',
            related_id=att_id,
            dedup_key=f"att_dec:{att_id}:{clean_dec}"
        )

        cursor.execute('SELECT * FROM attendance WHERE id = ?', (att_id,))
        return cursor.fetchone()


def record_attendance(job_id: str, worker_id: str, work_date: str, status: str = 'Present', marked_by: str = None, notes: str = ''):
    with db_transaction() as (conn, cursor):
        now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        check_in = now_ts if status in ('Present', 'Half-Day', 'Completed') else None
        cursor.execute('''
        INSERT INTO attendance (job_id, worker_id, work_date, check_in_at, status, marked_by, notes, check_in_method, approval_status, approved_by, approved_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', 'Approved', ?, ?, ?)
        ON CONFLICT(job_id, worker_id, work_date) DO UPDATE SET
            status=excluded.status,
            marked_by=excluded.marked_by,
            notes=excluded.notes,
            approval_status='Approved',
            approved_by=excluded.approved_by,
            approved_at=excluded.approved_at,
            updated_at=excluded.updated_at,
            check_in_at=COALESCE(attendance.check_in_at, excluded.check_in_at)
        ''', (job_id, worker_id, work_date, check_in, status, marked_by, notes, marked_by, now_ts, now_ts))
        cursor.execute(
            'SELECT * FROM attendance WHERE job_id = ? AND worker_id = ? AND work_date = ?',
            (job_id, worker_id, work_date)
        )
        return cursor.fetchone()


def get_attendance(job_id: str = None, worker_id: str = None, employer_id: str = None, redact_coords: bool = False):
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT a.*,
               w.name AS worker_name, w.primary_category AS worker_trade,
               COALESCE(j.job_title, j.work_type) AS job_title, j.site_address,
               COALESCE(j.employer_id, j.admin_id) AS employer_id
        FROM attendance a
        LEFT JOIN workers w ON a.worker_id = w.id
        LEFT JOIN jobs j ON a.job_id = j.id
        WHERE 1=1
        '''
        params = []
        if job_id:
            sql += ' AND a.job_id = ?'
            params.append(job_id)
        if worker_id:
            sql += ' AND a.worker_id = ?'
            params.append(worker_id)
        if employer_id:
            sql += ' AND (j.employer_id = ? OR j.admin_id = ?)'
            params.extend([employer_id, employer_id])
        sql += ' ORDER BY a.work_date DESC, a.id DESC'
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        if redact_coords:
            for r in rows:
                for cf in ('check_in_lat', 'check_in_lng', 'check_out_lat', 'check_out_lng'):
                    r.pop(cf, None)
        return rows


def _hydrate_wage_row(row: dict) -> dict:
    if not row:
        return None
    r = dict(row)
    dw = r.get('daily_wage')
    days = r.get('days_worked')
    if days is None or float(days or 0) <= 0:
        days = 1.0
    if dw is None and r.get('agreed_amount') is not None:
        dw = round(float(r['agreed_amount']) / float(days), 2)
    r['days_worked'] = round(float(days), 2)
    r['daily_wage'] = round(float(dw or 0.0), 2)
    r['agreed_amount'] = round(float(r.get('agreed_amount') or 0.0), 2)
    r['bonus_amount'] = round(float(r.get('bonus_amount') or 0.0), 2)
    r['deduction_amount'] = round(float(r.get('deduction_amount') or 0.0), 2)
    r['net_amount'] = round(float(r.get('net_amount') or 0.0), 2)
    r['work_completed'] = bool(r.get('work_completed'))
    r['approval_status'] = r.get('approval_status') or 'Pending'
    return r


def get_wage_by_id(wage_id: int):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT w.*,
               wrk.name AS worker_name, wrk.primary_category AS worker_trade,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               j.site_address, j.employer_id AS job_employer_id, j.admin_id AS job_admin_id,
               j.daily_wage AS job_daily_wage,
               COALESCE(e.company, e.name) AS employer_name
        FROM wages w
        LEFT JOIN workers wrk ON w.worker_id = wrk.id
        LEFT JOIN jobs j ON w.job_id = j.id
        LEFT JOIN employers e ON COALESCE(w.employer_id, j.employer_id, j.admin_id) = e.id
        WHERE w.id = ?
        ''', (wage_id,))
        return _hydrate_wage_row(cursor.fetchone())


def create_wage_record(
    job_id: str,
    worker_id: str,
    work_date: str,
    agreed_amount: float = None,
    bonus_amount: float = 0.0,
    deduction_amount: float = 0.0,
    employer_id: str = None,
    daily_wage: float = None,
    days_worked: float = 1.0,
    work_completed: bool = False,
    approval_status: str = 'Pending',
    approved_by: str = None,
    notes: str = ''
):
    clean_date = str(work_date or '').strip()
    if not clean_date:
        raise ValueError('work_date is required.')

    days = round(float(1.0 if days_worked is None else days_worked), 2)
    if days <= 0 or days > 366:
        raise ValueError('days_worked must be between 0.25 and 366.')

    bonus = round(float(bonus_amount or 0.0), 2)
    deduction = round(float(deduction_amount or 0.0), 2)
    if bonus < 0 or deduction < 0:
        raise ValueError('Bonus and deduction amounts cannot be negative.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    clean_approval = 'Approved' if str(approval_status or '').strip().lower() == 'approved' else 'Pending'
    eff_completed = 1 if (work_completed or clean_approval == 'Approved') else 0

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Job not found.')

        cursor.execute('SELECT id, name FROM workers WHERE id = ?', (worker_id,))
        worker = cursor.fetchone()
        if not worker:
            raise LookupError('Worker not found.')

        cursor.execute(
            "SELECT agreed_daily_wage, status FROM applications WHERE job_id = ? AND worker_id = ? AND status NOT IN ('Rejected', 'Withdrawn')",
            (job_id, worker_id)
        )
        app_row = cursor.fetchone()
        if not app_row:
            cursor.execute('SELECT id FROM attendance WHERE job_id = ? AND worker_id = ? LIMIT 1', (job_id, worker_id))
            if not cursor.fetchone():
                raise PermissionError('Worker must be assigned/accepted or have attendance recorded for this job.')

        if daily_wage is not None:
            dw = round(float(daily_wage), 2)
            if dw <= 0:
                raise ValueError('daily_wage must be greater than zero.')
            agreed = round(dw * days, 2)
        elif agreed_amount is not None:
            agreed = round(float(agreed_amount), 2)
            if agreed <= 0:
                raise ValueError('agreed_amount must be greater than zero.')
            dw = round(agreed / days, 2)
        else:
            fallback_dw = (app_row.get('agreed_daily_wage') if app_row else None) or parse_wage_amount(job.get('daily_wage'))
            dw = round(float(fallback_dw or 0.0), 2)
            if dw <= 0:
                raise ValueError('Agreed daily wage is required.')
            agreed = round(dw * days, 2)

        net_amount = round(agreed + bonus - deduction, 2)
        if net_amount <= 0:
            raise ValueError('Total payable amount must be greater than zero.')

        eff_emp_id = employer_id or job.get('employer_id') or job.get('admin_id')

        cursor.execute(
            'SELECT id, status FROM wages WHERE job_id = ? AND worker_id = ? AND work_date = ?',
            (job_id, worker_id, clean_date)
        )
        existing_wage = cursor.fetchone()
        if existing_wage:
            if existing_wage.get('status') == 'Paid':
                raise ValueError('Cannot modify a wage record that has already been Paid.')
            cursor.execute(
                "SELECT id, status FROM payments WHERE wage_id = ? AND status IN ('Pending', 'Processing', 'Paid', 'Completed') LIMIT 1",
                (existing_wage['id'],)
            )
            if cursor.fetchone():
                raise ValueError('Cannot modify a wage record while a payment is Pending or Processing.')

        app_at = now_ts if clean_approval == 'Approved' else None
        app_by = approved_by if clean_approval == 'Approved' else None

        cursor.execute('''
        INSERT INTO wages (
            job_id, worker_id, employer_id, work_date, daily_wage, days_worked,
            agreed_amount, bonus_amount, deduction_amount, net_amount, status,
            work_completed, approval_status, approved_by, approved_at, notes, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?, ?, ?, ?, ?, ?)
        ON CONFLICT(job_id, worker_id, work_date) DO UPDATE SET
            employer_id=COALESCE(excluded.employer_id, wages.employer_id),
            daily_wage=excluded.daily_wage,
            days_worked=excluded.days_worked,
            agreed_amount=excluded.agreed_amount,
            bonus_amount=excluded.bonus_amount,
            deduction_amount=excluded.deduction_amount,
            net_amount=excluded.net_amount,
            work_completed=CASE WHEN excluded.work_completed = 1 THEN 1 ELSE wages.work_completed END,
            approval_status=CASE WHEN excluded.approval_status = 'Approved' THEN 'Approved' ELSE wages.approval_status END,
            approved_by=COALESCE(excluded.approved_by, wages.approved_by),
            approved_at=COALESCE(excluded.approved_at, wages.approved_at),
            notes=COALESCE(NULLIF(excluded.notes, ''), wages.notes),
            updated_at=excluded.updated_at
        ''', (
            job_id, worker_id, eff_emp_id, clean_date, dw, days,
            agreed, bonus, deduction, net_amount, eff_completed,
            clean_approval, app_by, app_at, str(notes or '').strip(), now_ts
        ))

        cursor.execute(
            'SELECT * FROM wages WHERE job_id = ? AND worker_id = ? AND work_date = ?',
            (job_id, worker_id, clean_date)
        )
        saved = cursor.fetchone()

        job_title = job.get('job_title') or job.get('work_type') or 'Job'
        if clean_approval == 'Approved' and saved:
            _insert_notification(
                conn, cursor,
                'worker', worker_id,
                f"Wage Approved: {job_title}",
                f"Your completed work ({days} day(s) @ ₹{dw}/day = ₹{net_amount} payable) for '{job_title}' was approved.",
                notif_type='wage_approved',
                job_id=job_id,
                related_type='wage',
                related_id=saved['id'],
                dedup_key=f"wage_app:{saved['id']}:{net_amount}"
            )

        return _hydrate_wage_row(saved)


def approve_wage_record(wage_id: int, actor_role: str, actor_id: str, work_completed: bool = True, notes: str = '') -> dict:
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT w.*, j.employer_id AS job_employer_id, j.admin_id AS job_admin_id,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title
        FROM wages w
        LEFT JOIN jobs j ON w.job_id = j.id
        WHERE w.id = ?
        ''', (wage_id,))
        rec = cursor.fetchone()
        if not rec:
            raise LookupError('Wage record not found.')

        if actor_role != 'platform_admin' and actor_id not in (rec.get('employer_id'), rec.get('job_employer_id'), rec.get('job_admin_id')):
            raise PermissionError('You can only approve wages for your own jobs.')

        eff_completed = 1 if work_completed else int(rec.get('work_completed') or 0)
        cursor.execute('''
        UPDATE wages
        SET work_completed = ?, approval_status = 'Approved', approved_by = ?, approved_at = ?,
            notes = COALESCE(NULLIF(?, ''), notes), updated_at = ?
        WHERE id = ?
        ''', (eff_completed, actor_id, now_ts, str(notes or '').strip(), now_ts, wage_id))

        job_title = rec.get('job_title') or rec.get('job_id')
        _insert_notification(
            conn, cursor,
            'worker', rec['worker_id'],
            f"Wage Approved: {job_title}",
            f"Work completion & payable wage of ₹{rec['net_amount']} for '{job_title}' ({rec['work_date']}) was approved.",
            notif_type='wage_approved',
            job_id=rec['job_id'],
            related_type='wage',
            related_id=wage_id,
            dedup_key=f"wage_app:{wage_id}"
        )

        cursor.execute('SELECT * FROM wages WHERE id = ?', (wage_id,))
        return _hydrate_wage_row(cursor.fetchone())


def calculate_job_wages_from_attendance(job_id: str, actor_role: str, actor_id: str) -> dict:
    """Calculates and records/updates pending wages for accepted workers using Approved attendance days."""
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Job not found.')
        if actor_role != 'platform_admin' and actor_id not in (job.get('employer_id'), job.get('admin_id')):
            raise PermissionError('You can only calculate wages for your own jobs.')

        cursor.execute('''
        SELECT a.worker_id, a.agreed_daily_wage,
               (SELECT COUNT(*) FROM attendance att
                WHERE att.job_id = a.job_id AND att.worker_id = a.worker_id AND att.approval_status = 'Approved') AS approved_days,
               (SELECT MAX(att.work_date) FROM attendance att
                WHERE att.job_id = a.job_id AND att.worker_id = a.worker_id AND att.approval_status = 'Approved') AS latest_date
        FROM applications a
        WHERE a.job_id = ? AND a.status IN ('Accepted', 'Confirmed', 'Completed')
        ''', (job_id,))
        assigned = cursor.fetchall()

    created_or_updated = []
    skipped_no_attendance = []
    skipped_locked = []
    default_job_wage = parse_wage_amount(job.get('daily_wage'))

    for row in assigned:
        days = int(row.get('approved_days') or 0)
        if days <= 0:
            skipped_no_attendance.append(row['worker_id'])
            continue
        dw = float(row.get('agreed_daily_wage') or default_job_wage or 0.0)
        if dw <= 0:
            skipped_locked.append(row['worker_id'])
            continue
        work_date = row.get('latest_date') or job.get('work_date') or datetime.now(timezone.utc).strftime('%Y-%m-%d')
        try:
            saved = create_wage_record(
                job_id=job_id,
                worker_id=row['worker_id'],
                work_date=work_date,
                daily_wage=dw,
                days_worked=float(days),
                employer_id=job.get('employer_id') or job.get('admin_id'),
                work_completed=True,
                approval_status='Approved',
                approved_by=actor_id,
                notes=f"Auto-calculated from {days} approved attendance day(s)"
            )
            created_or_updated.append(saved)
        except ValueError:
            skipped_locked.append(row['worker_id'])

    return {
        'job_id': job_id,
        'processed': len(created_or_updated),
        'wages': created_or_updated,
        'skipped_no_approved_attendance': skipped_no_attendance,
        'skipped_paid_or_locked': skipped_locked,
    }


def get_wages(worker_id: str = None, job_id: str = None, employer_id: str = None, status: str = None):
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT w.*,
               wrk.name AS worker_name, wrk.primary_category AS worker_trade,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               j.site_address, j.daily_wage AS job_daily_wage,
               COALESCE(e.company, e.name) AS employer_name,
               (SELECT p.id FROM payments p WHERE p.wage_id = w.id ORDER BY p.id DESC LIMIT 1) AS payment_id,
               (SELECT p.status FROM payments p WHERE p.wage_id = w.id ORDER BY p.id DESC LIMIT 1) AS payment_status,
               (SELECT p.transaction_ref FROM payments p WHERE p.wage_id = w.id ORDER BY p.id DESC LIMIT 1) AS payment_transaction_ref,
               (SELECT p.paid_at FROM payments p WHERE p.wage_id = w.id ORDER BY p.id DESC LIMIT 1) AS payment_paid_at
        FROM wages w
        LEFT JOIN workers wrk ON w.worker_id = wrk.id
        LEFT JOIN jobs j ON w.job_id = j.id
        LEFT JOIN employers e ON COALESCE(w.employer_id, j.employer_id, j.admin_id) = e.id
        WHERE 1=1
        '''
        params = []
        if worker_id:
            sql += ' AND w.worker_id = ?'
            params.append(worker_id)
        if job_id:
            sql += ' AND w.job_id = ?'
            params.append(job_id)
        if employer_id:
            sql += ' AND (w.employer_id = ? OR j.employer_id = ? OR j.admin_id = ?)'
            params.extend([employer_id, employer_id, employer_id])
        if status:
            sql += ' AND w.status = ?'
            params.append(status)
        sql += ' ORDER BY w.work_date DESC, w.id DESC'
        cursor.execute(sql, params)
        return [_hydrate_wage_row(r) for r in cursor.fetchall()]


def get_wage_and_payment_summary(worker_id: str = None, employer_id: str = None) -> dict:
    wages = get_wages(worker_id=worker_id, employer_id=employer_id)
    payments = get_payments(worker_id=worker_id, employer_id=employer_id)
    total_payable = round(sum(float(w.get('net_amount') or 0.0) for w in wages), 2)
    paid_amount = round(sum(float(w.get('net_amount') or 0.0) for w in wages if w.get('status') == 'Paid'), 2)
    pending_amount = round(sum(float(w.get('net_amount') or 0.0) for w in wages if w.get('status') != 'Paid'), 2)
    approved_days = round(sum(float(w.get('days_worked') or 0.0) for w in wages if w.get('approval_status') == 'Approved'), 2)
    return {
        'total_wage_records': len(wages),
        'total_payable': total_payable,
        'paid_amount': paid_amount,
        'pending_amount': pending_amount,
        'approved_work_days': approved_days,
        'payment_counts': {
            'Pending': sum(1 for p in payments if p.get('status') == 'Pending'),
            'Processing': sum(1 for p in payments if p.get('status') == 'Processing'),
            'Paid': sum(1 for p in payments if p.get('status') in ('Paid', 'Completed')),
            'Failed': sum(1 for p in payments if p.get('status') == 'Failed'),
        }
    }


def _generate_transaction_ref() -> str:
    return f"LLTXN-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{secrets.token_hex(4).upper()}"


def _sanitize_payment_row(row: dict, include_sensitive: bool = False) -> dict:
    if not row:
        return None
    out = dict(row)
    if out.get('status') == 'Completed':
        out['status'] = 'Paid'
    if not include_sensitive:
        out.pop('gateway_signature', None)
    return out


def initiate_wage_payment(
    wage_id: int,
    actor_role: str,
    actor_id: str,
    payment_method: str = 'Razorpay',
    use_gateway: bool = True
) -> dict:
    """
    Initiates a payment for an existing wage record in Pending/Processing state.
    Enforces ownership, prevents duplicate payments at both app and DB index layers,
    generates a unique transaction_ref, and creates a sandbox Razorpay order when configured.
    Never marks a payment Paid at initiation time.
    """
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    clean_method = str(payment_method or 'Razorpay').strip()[:40] or 'Razorpay'
    payment_id = None
    tx_ref = _generate_transaction_ref()

    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT w.*, j.employer_id AS job_employer_id, j.admin_id AS job_admin_id,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               wrk.name AS worker_name
        FROM wages w
        LEFT JOIN jobs j ON w.job_id = j.id
        LEFT JOIN workers wrk ON w.worker_id = wrk.id
        WHERE w.id = ?
        ''', (wage_id,))
        wage = cursor.fetchone()
        if not wage:
            raise LookupError('Wage record not found.')

        emp_owner = wage.get('employer_id') or wage.get('job_employer_id') or wage.get('job_admin_id')
        if actor_role != 'platform_admin' and actor_id not in (wage.get('employer_id'), wage.get('job_employer_id'), wage.get('job_admin_id')):
            raise PermissionError('You can only initiate payments for your own wage records.')

        amount = round(float(wage.get('net_amount') or 0.0), 2)
        if amount <= 0:
            raise ValueError('Wage amount payable must be greater than zero.')

        if wage.get('status') == 'Paid':
            raise ValueError('DUPLICATE_PAYMENT: This wage record has already been Paid.')

        cursor.execute(
            "SELECT id, status, transaction_ref FROM payments WHERE wage_id = ? AND status IN ('Pending', 'Processing', 'Paid', 'Completed') LIMIT 1",
            (wage_id,)
        )
        dup = cursor.fetchone()
        if dup:
            raise ValueError(
                f"DUPLICATE_PAYMENT: Payment {dup['transaction_ref'] or dup['id']} is already '{dup['status']}' for this wage."
            )

        try:
            if conn.use_pg:
                cursor.execute('''
                INSERT INTO payments (
                    wage_id, job_id, worker_id, employer_id, amount,
                    payment_method, transaction_ref, status, gateway_provider,
                    currency, initiated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', 'razorpay', 'INR', ?, ?)
                RETURNING id
                ''', (wage_id, wage['job_id'], wage['worker_id'], emp_owner, amount, clean_method, tx_ref, actor_id, now_ts))
                payment_id = cursor.fetchone()['id']
            else:
                cursor.execute('''
                INSERT INTO payments (
                    wage_id, job_id, worker_id, employer_id, amount,
                    payment_method, transaction_ref, status, gateway_provider,
                    currency, initiated_by, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Pending', 'razorpay', 'INR', ?, ?)
                ''', (wage_id, wage['job_id'], wage['worker_id'], emp_owner, amount, clean_method, tx_ref, actor_id, now_ts))
                payment_id = cursor.lastrowid
        except Exception as exc:
            err_msg = str(exc).lower()
            if 'unique' in err_msg or 'duplicate' in err_msg or 'constraint' in err_msg:
                raise ValueError('DUPLICATE_PAYMENT: A payment for this wage record already exists or is processing.') from exc
            raise

    gw_status = payment_service.get_payment_gateway_status()
    gateway_order = None
    gateway_error = None

    if use_gateway and gw_status['configured'] and gw_status['mode'] != 'live_blocked':
        try:
            order = payment_service.create_razorpay_order(
                amount_inr=amount,
                receipt=tx_ref,
                notes={
                    'payment_id': payment_id,
                    'wage_id': wage_id,
                    'job_id': wage['job_id'],
                    'worker_id': wage['worker_id'],
                }
            )
            gateway_order = order
            with db_transaction() as (conn, cursor):
                upd_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
                cursor.execute('''
                UPDATE payments
                SET status = 'Processing', gateway_order_id = ?, updated_at = ?
                WHERE id = ? AND status = 'Pending'
                ''', (order['id'], upd_ts, payment_id))
                job_title = wage.get('job_title') or wage['job_id']
                _insert_notification(
                    conn, cursor,
                    'worker', wage['worker_id'],
                    f"Payment Processing: ₹{amount}",
                    f"Employer initiated a ₹{amount} payment ({tx_ref}) for '{job_title}'.",
                    notif_type='payment_processing',
                    job_id=wage['job_id'],
                    related_type='payment',
                    related_id=payment_id,
                    dedup_key=f"pay_proc:{payment_id}"
                )
        except Exception as exc:
            gateway_error = str(exc)
            with db_transaction() as (conn, cursor):
                fail_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
                cursor.execute('''
                UPDATE payments
                SET status = 'Failed', failure_reason = ?, updated_at = ?
                WHERE id = ? AND status IN ('Pending', 'Processing')
                ''', (gateway_error[:300], fail_ts, payment_id))
                _insert_notification(
                    conn, cursor,
                    'admin', emp_owner or 'all',
                    f"Payment Order Failed ({tx_ref})",
                    f"Gateway order creation failed for ₹{amount}: {gateway_error[:180]}",
                    notif_type='payment_failed',
                    job_id=wage['job_id'],
                    related_type='payment',
                    related_id=payment_id,
                    dedup_key=f"pay_fail_init:{payment_id}"
                )
    else:
        if use_gateway and (not gw_status.get('configured') or gw_status.get('mode') == 'live_blocked'):
            gateway_error = gw_status.get('error') or 'Payment gateway is not configured yet on this server. Payment saved as Pending.'
        with db_transaction() as (conn, cursor):
            job_title = wage.get('job_title') or wage['job_id']
            _insert_notification(
                conn, cursor,
                'worker', wage['worker_id'],
                f"Payment Pending: ₹{amount}",
                f"Payment record {tx_ref} (₹{amount}) for '{job_title}' is Pending gateway checkout.",
                notif_type='payment_pending',
                job_id=wage['job_id'],
                related_type='payment',
                related_id=payment_id,
                dedup_key=f"pay_pend:{payment_id}"
            )

    payment_row = get_payment_by_id(payment_id)
    return {
        'payment': _sanitize_payment_row(payment_row),
        'gateway': gw_status,
        'order': gateway_order,
        'gateway_error': gateway_error,
    }


def _apply_verified_paid_state(conn, cursor, payment_row: dict, gateway_payment_id: str, gateway_signature: str = '', now_ts: str = None):
    now_ts = now_ts or datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    cursor.execute('''
    UPDATE payments
    SET status = 'Paid', gateway_payment_id = ?, gateway_signature = ?,
        paid_at = COALESCE(paid_at, ?), verified_at = ?, failure_reason = NULL, updated_at = ?
    WHERE id = ?
    ''', (gateway_payment_id, gateway_signature or '', now_ts, now_ts, now_ts, payment_row['id']))

    if payment_row.get('wage_id'):
        cursor.execute('''
        UPDATE wages
        SET status = 'Paid', approval_status = 'Approved', work_completed = 1, updated_at = ?
        WHERE id = ?
        ''', (now_ts, payment_row['wage_id']))

    tx_ref = payment_row.get('transaction_ref') or f"PAY-{payment_row['id']}"
    amount = payment_row.get('amount')
    job_id = payment_row.get('job_id')

    _insert_notification(
        conn, cursor,
        'worker', payment_row['worker_id'],
        f"Payment Received: ₹{amount}",
        f"Your wage payment of ₹{amount} ({tx_ref}) has been verified and Paid.",
        notif_type='payment_paid',
        job_id=job_id,
        related_type='payment',
        related_id=payment_row['id'],
        dedup_key=f"pay_paid_w:{payment_row['id']}"
    )
    if payment_row.get('employer_id'):
        _insert_notification(
            conn, cursor,
            'admin', payment_row['employer_id'],
            f"Payment Verified & Paid: ₹{amount}",
            f"Payment {tx_ref} of ₹{amount} verified successfully via gateway.",
            notif_type='payment_paid',
            job_id=job_id,
            related_type='payment',
            related_id=payment_row['id'],
            dedup_key=f"pay_paid_e:{payment_row['id']}"
        )


def verify_gateway_payment(
    payment_id: int,
    actor_role: str,
    actor_id: str,
    gateway_order_id: str,
    gateway_payment_id: str,
    gateway_signature: str
) -> dict:
    """
    Verifies a payment strictly on the backend using Razorpay HMAC-SHA256 signature
    (and optional Razorpay API fetch). Never marks Paid solely from frontend request status.
    """
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM payments WHERE id = ?', (payment_id,))
        payment = cursor.fetchone()
        if not payment:
            raise LookupError('Payment record not found.')

        if actor_role != 'platform_admin' and actor_id != payment.get('employer_id'):
            raise PermissionError('You can only verify your own payments.')

        if payment.get('status') in ('Paid', 'Completed'):
            if payment.get('gateway_payment_id') == gateway_payment_id:
                return {'verified': True, 'already_paid': True, 'payment': _sanitize_payment_row(get_payment_by_id(payment_id))}
            raise ValueError('DUPLICATE_PAYMENT: This payment is already marked Paid.')

        if payment.get('status') == 'Failed':
            raise ValueError('This payment attempt has already failed. Initiate a new payment to retry.')

        if not payment.get('gateway_order_id') or payment.get('gateway_order_id') != gateway_order_id:
            raise ValueError('Gateway order ID does not match this payment record.')

    check = payment_service.verify_razorpay_payment(
        order_id=gateway_order_id,
        payment_id=gateway_payment_id,
        signature=gateway_signature,
        expected_amount_inr=payment.get('amount')
    )

    if not check.get('verified'):
        fail_reason = check.get('reason') or 'Backend payment signature verification failed.'
        with db_transaction() as (conn, cursor):
            cursor.execute('''
            UPDATE payments
            SET status = 'Failed', gateway_payment_id = COALESCE(?, gateway_payment_id),
                failure_reason = ?, updated_at = ?
            WHERE id = ? AND status IN ('Pending', 'Processing')
            ''', (gateway_payment_id or None, fail_reason[:300], now_ts, payment_id))
            _insert_notification(
                conn, cursor,
                'admin', payment.get('employer_id') or 'all',
                f"Payment Verification Failed: {payment.get('transaction_ref')}",
                fail_reason[:220],
                notif_type='payment_failed',
                job_id=payment.get('job_id'),
                related_type='payment',
                related_id=payment_id,
                dedup_key=f"pay_vfail:{payment_id}"
            )
            _insert_notification(
                conn, cursor,
                'worker', payment['worker_id'],
                f"Payment Failed: ₹{payment['amount']}",
                f"Payment {payment.get('transaction_ref')} could not be verified. Employer may retry.",
                notif_type='payment_failed',
                job_id=payment.get('job_id'),
                related_type='payment',
                related_id=payment_id,
                dedup_key=f"pay_vfail_w:{payment_id}"
            )
        return {'verified': False, 'error': fail_reason, 'payment': _sanitize_payment_row(get_payment_by_id(payment_id))}

    with db_transaction() as (conn, cursor):
        _apply_verified_paid_state(conn, cursor, payment, gateway_payment_id, gateway_signature, now_ts=now_ts)

    return {'verified': True, 'already_paid': False, 'payment': _sanitize_payment_row(get_payment_by_id(payment_id))}


def mark_payment_failed(payment_id: int, actor_role: str, actor_id: str, reason: str = '') -> dict:
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    clean_reason = str(reason or 'Payment cancelled or failed at gateway').strip()[:300]
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM payments WHERE id = ?', (payment_id,))
        payment = cursor.fetchone()
        if not payment:
            raise LookupError('Payment record not found.')
        if actor_role != 'platform_admin' and actor_id != payment.get('employer_id'):
            raise PermissionError('You can only update your own payment records.')
        if payment.get('status') in ('Paid', 'Completed'):
            raise ValueError('Cannot mark an already Paid payment as Failed.')

        cursor.execute('''
        UPDATE payments SET status = 'Failed', failure_reason = ?, updated_at = ?
        WHERE id = ? AND status IN ('Pending', 'Processing', 'Failed')
        ''', (clean_reason, now_ts, payment_id))

        _insert_notification(
            conn, cursor,
            'worker', payment['worker_id'],
            f"Payment Failed: ₹{payment['amount']}",
            f"Payment {payment.get('transaction_ref')} failed: {clean_reason}",
            notif_type='payment_failed',
            job_id=payment.get('job_id'),
            related_type='payment',
            related_id=payment_id,
            dedup_key=f"pay_fail_w:{payment_id}"
        )
        if payment.get('employer_id'):
            _insert_notification(
                conn, cursor,
                'admin', payment['employer_id'],
                f"Payment Failed: {payment.get('transaction_ref')}",
                f"Payment attempt of ₹{payment['amount']} failed ({clean_reason}). You can initiate a retry.",
                notif_type='payment_failed',
                job_id=payment.get('job_id'),
                related_type='payment',
                related_id=payment_id,
                dedup_key=f"pay_fail_e:{payment_id}"
            )
    return _sanitize_payment_row(get_payment_by_id(payment_id))


def process_razorpay_webhook(raw_body: bytes, signature_header: str, event_id_header: str = '') -> dict:
    """
    Processes Razorpay webhook callbacks securely:
    - Verifies X-Razorpay-Signature HMAC-SHA256 using RAZORPAY_WEBHOOK_SECRET.
    - Deduplicates by event_id / payload_hash in payment_webhook_events.
    - Updates payment + wage records cleanly and sends notifications.
    """
    if not payment_service.verify_razorpay_webhook_signature(raw_body, signature_header):
        raise PermissionError('Invalid webhook signature.')

    try:
        payload = json.loads(raw_body.decode('utf-8'))
    except Exception as exc:
        raise ValueError('Invalid webhook JSON payload.') from exc

    event_type = str(payload.get('event') or '').strip()
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    event_id = str(event_id_header or payload.get('id') or f"{event_type}:{payload_hash[:24]}").strip()

    entity = (((payload.get('payload') or {}).get('payment') or {}).get('entity')) or {}
    order_id = str(entity.get('order_id') or '').strip()
    gw_payment_id = str(entity.get('id') or '').strip()
    amount_paise = int(entity.get('amount') or 0)
    err_desc = str(entity.get('error_description') or entity.get('error_reason') or 'Gateway reported payment failure').strip()
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT id FROM payment_webhook_events WHERE event_id = ?', (event_id,))
        if cursor.fetchone():
            return {'processed': True, 'duplicate_event': True, 'event_id': event_id}

        cursor.execute('''
        INSERT INTO payment_webhook_events (
            gateway_provider, event_id, event_type, gateway_order_id,
            gateway_payment_id, payload_hash, signature_valid, processed_at
        ) VALUES ('razorpay', ?, ?, ?, ?, ?, 1, ?)
        ''', (event_id, event_type, order_id or None, gw_payment_id or None, payload_hash, now_ts))

        payment = None
        if order_id:
            cursor.execute('SELECT * FROM payments WHERE gateway_order_id = ? LIMIT 1', (order_id,))
            payment = cursor.fetchone()
        if not payment:
            return {'processed': True, 'duplicate_event': False, 'matched_payment': False, 'event_id': event_id}

        expected_paise = int(round(float(payment['amount']) * 100))
        if amount_paise and amount_paise != expected_paise:
            cursor.execute('''
            UPDATE payments SET status = 'Failed', failure_reason = ?, updated_at = ?
            WHERE id = ? AND status IN ('Pending', 'Processing')
            ''', ('Webhook amount mismatch', now_ts, payment['id']))
            return {'processed': True, 'matched_payment': True, 'status': 'Failed', 'reason': 'amount_mismatch'}

        if event_type in ('payment.captured', 'order.paid') and payment.get('status') not in ('Paid', 'Completed'):
            _apply_verified_paid_state(conn, cursor, payment, gw_payment_id, signature_header or '', now_ts=now_ts)
            return {'processed': True, 'matched_payment': True, 'payment_id': payment['id'], 'status': 'Paid'}

        if event_type == 'payment.failed' and payment.get('status') in ('Pending', 'Processing'):
            cursor.execute('''
            UPDATE payments SET status = 'Failed', gateway_payment_id = COALESCE(?, gateway_payment_id),
                failure_reason = ?, updated_at = ?
            WHERE id = ?
            ''', (gw_payment_id or None, err_desc[:300], now_ts, payment['id']))
            _insert_notification(
                conn, cursor,
                'worker', payment['worker_id'],
                f"Payment Failed: ₹{payment['amount']}",
                f"Payment {payment.get('transaction_ref')} failed: {err_desc[:180]}",
                notif_type='payment_failed',
                job_id=payment.get('job_id'),
                related_type='payment',
                related_id=payment['id'],
                dedup_key=f"pay_wh_fail_w:{payment['id']}"
            )
            if payment.get('employer_id'):
                _insert_notification(
                    conn, cursor,
                    'admin', payment['employer_id'],
                    f"Payment Failed: {payment.get('transaction_ref')}",
                    f"Webhook reported failure for ₹{payment['amount']}: {err_desc[:180]}",
                    notif_type='payment_failed',
                    job_id=payment.get('job_id'),
                    related_type='payment',
                    related_id=payment['id'],
                    dedup_key=f"pay_wh_fail_e:{payment['id']}"
                )
            return {'processed': True, 'matched_payment': True, 'payment_id': payment['id'], 'status': 'Failed'}

    return {'processed': True, 'duplicate_event': False, 'matched_payment': True, 'event_id': event_id}


def get_payment_by_id(payment_id: int):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT p.*,
               wrk.name AS worker_name, wrk.primary_category AS worker_trade,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               COALESCE(e.company, e.name) AS employer_name,
               w.work_date, w.daily_wage, w.days_worked, w.net_amount AS wage_net_amount
        FROM payments p
        LEFT JOIN workers wrk ON p.worker_id = wrk.id
        LEFT JOIN jobs j ON p.job_id = j.id
        LEFT JOIN employers e ON COALESCE(p.employer_id, j.employer_id, j.admin_id) = e.id
        LEFT JOIN wages w ON p.wage_id = w.id
        WHERE p.id = ?
        ''', (payment_id,))
        return cursor.fetchone()


def get_payments(worker_id: str = None, employer_id: str = None, job_id: str = None, status: str = None, include_sensitive: bool = False):
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT p.*,
               wrk.name AS worker_name, wrk.primary_category AS worker_trade,
               COALESCE(NULLIF(j.job_title, ''), j.work_type) AS job_title,
               COALESCE(e.company, e.name) AS employer_name,
               w.work_date, w.daily_wage, w.days_worked, w.net_amount AS wage_net_amount
        FROM payments p
        LEFT JOIN workers wrk ON p.worker_id = wrk.id
        LEFT JOIN jobs j ON p.job_id = j.id
        LEFT JOIN employers e ON COALESCE(p.employer_id, j.employer_id, j.admin_id) = e.id
        LEFT JOIN wages w ON p.wage_id = w.id
        WHERE 1=1
        '''
        params = []
        if worker_id:
            sql += ' AND p.worker_id = ?'
            params.append(worker_id)
        if employer_id:
            sql += ' AND p.employer_id = ?'
            params.append(employer_id)
        if job_id:
            sql += ' AND p.job_id = ?'
            params.append(job_id)
        if status:
            sql += ' AND p.status = ?'
            params.append(status)
        sql += ' ORDER BY p.id DESC'
        cursor.execute(sql, params)
        return [_sanitize_payment_row(r, include_sensitive=include_sensitive) for r in cursor.fetchall()]


def _recompute_target_rating(cursor, target_type: str, target_id: str) -> tuple:
    cursor.execute(
        'SELECT AVG(rating) AS avg_r, COUNT(*) AS cnt FROM reviews WHERE target_type = ? AND target_id = ? AND COALESCE(is_hidden, 0) = 0',
        (target_type, target_id)
    )
    agg = cursor.fetchone()
    avg_r = round(float(agg['avg_r'] or 0.0), 2) if agg and agg.get('cnt') else 0.0
    cnt = int(agg['cnt'] or 0) if agg else 0
    if target_type == 'worker':
        cursor.execute('UPDATE workers SET rating_avg = ?, total_ratings = ? WHERE id = ?', (avg_r, cnt, target_id))
    elif target_type == 'employer':
        cursor.execute('UPDATE employers SET rating_avg = ?, total_ratings = ? WHERE id = ?', (avg_r, cnt, target_id))
    return avg_r, cnt


def create_review(reviewer_type: str, reviewer_id: str, target_type: str, target_id: str, rating: int, comment: str = '', job_id: str = None):
    r_type = 'employer' if reviewer_type == 'admin' else str(reviewer_type or '').strip()
    t_type = 'employer' if target_type == 'admin' else str(target_type or '').strip()
    clean_job_id = str(job_id or '').strip()
    if not clean_job_id:
        raise ValueError('job_id is required to submit a verified review.')
    if (r_type, t_type) not in (('worker', 'employer'), ('employer', 'worker')):
        raise PermissionError('Reviews can only be exchanged between workers and employers on completed jobs.')
    if reviewer_id == target_id:
        raise PermissionError('You cannot review your own account.')

    try:
        rating_int = int(rating)
    except (TypeError, ValueError):
        raise ValueError('Rating must be an integer between 1 and 5.')
    if rating_int < 1 or rating_int > 5:
        raise ValueError('Rating must be between 1 and 5 stars.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    clean_comment = str(comment or '').strip()[:500]

    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (clean_job_id,))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Job not found.')

        job_emp = job.get('employer_id') or job.get('admin_id')
        if r_type == 'employer':
            if reviewer_id not in (job.get('employer_id'), job.get('admin_id')):
                raise PermissionError('You can only review workers on your own completed jobs.')
            worker_ref = target_id
        else:
            if target_id not in (job.get('employer_id'), job.get('admin_id')):
                raise PermissionError('Target employer does not own this job.')
            worker_ref = reviewer_id

        cursor.execute(
            "SELECT id, status FROM applications WHERE job_id = ? AND worker_id = ?",
            (clean_job_id, worker_ref)
        )
        app_row = cursor.fetchone()
        if not app_row or app_row.get('status') != 'Completed':
            raise PermissionError('Reviews are only allowed after both parties have a Completed assignment on this job.')

        cursor.execute('''
        SELECT id FROM reviews
        WHERE job_id = ? AND reviewer_type = ? AND reviewer_id = ? AND target_type = ? AND target_id = ?
        ''', (clean_job_id, r_type, reviewer_id, t_type, target_id))
        if cursor.fetchone():
            raise ValueError('DUPLICATE_REVIEW: You have already submitted a review for this completed job.')

        try:
            if conn.use_pg:
                cursor.execute('''
                INSERT INTO reviews (
                    job_id, reviewer_type, reviewer_id, target_type, target_id,
                    rating, comment, is_hidden, moderation_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'Visible', ?)
                RETURNING id
                ''', (clean_job_id, r_type, reviewer_id, t_type, target_id, rating_int, clean_comment, now_ts))
                rev_id = cursor.fetchone()['id']
            else:
                cursor.execute('''
                INSERT INTO reviews (
                    job_id, reviewer_type, reviewer_id, target_type, target_id,
                    rating, comment, is_hidden, moderation_status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'Visible', ?)
                ''', (clean_job_id, r_type, reviewer_id, t_type, target_id, rating_int, clean_comment, now_ts))
                rev_id = cursor.lastrowid
        except Exception as exc:
            if 'unique' in str(exc).lower() or 'duplicate' in str(exc).lower():
                raise ValueError('DUPLICATE_REVIEW: You have already submitted a review for this completed job.') from exc
            raise

        _recompute_target_rating(cursor, t_type, target_id)

        job_title = job.get('job_title') or job.get('work_type') or clean_job_id
        notif_rec_type = 'worker' if t_type == 'worker' else 'admin'
        _insert_notification(
            conn, cursor,
            notif_rec_type, target_id,
            f"New {rating_int}★ Review Received",
            f"You received a {rating_int}-star review for completed job '{job_title}'.",
            notif_type='review_received',
            job_id=clean_job_id,
            related_type='review',
            related_id=rev_id,
            dedup_key=f"rev:{rev_id}"
        )

        cursor.execute('SELECT * FROM reviews WHERE id = ?', (rev_id,))
        return cursor.fetchone()


def get_review_by_id(review_id: int):
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM reviews WHERE id = ?', (review_id,))
        return cursor.fetchone()


def get_reviews(
    target_type: str = None,
    target_id: str = None,
    job_id: str = None,
    reviewer_id: str = None,
    include_hidden: bool = False
):
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT r.*,
               COALESCE(NULLIF(j.job_title, ''), j.work_type, r.job_id) AS job_title,
               CASE
                   WHEN r.reviewer_type = 'worker' THEN (SELECT w.name FROM workers w WHERE w.id = r.reviewer_id)
                   WHEN r.reviewer_type IN ('employer', 'admin') THEN (SELECT COALESCE(NULLIF(e.company, ''), e.name) FROM employers e WHERE e.id = r.reviewer_id)
                   ELSE r.reviewer_id
               END AS reviewer_name,
               CASE
                   WHEN r.target_type = 'worker' THEN (SELECT w.name FROM workers w WHERE w.id = r.target_id)
                   WHEN r.target_type IN ('employer', 'admin') THEN (SELECT COALESCE(NULLIF(e.company, ''), e.name) FROM employers e WHERE e.id = r.target_id)
                   ELSE r.target_id
               END AS target_name
        FROM reviews r
        LEFT JOIN jobs j ON r.job_id = j.id
        WHERE 1=1
        '''
        params = []
        if not include_hidden:
            sql += ' AND COALESCE(r.is_hidden, 0) = 0'
        if target_type:
            t_norm = 'employer' if target_type == 'admin' else target_type
            sql += ' AND r.target_type = ?'
            params.append(t_norm)
        if target_id:
            sql += ' AND r.target_id = ?'
            params.append(target_id)
        if job_id:
            sql += ' AND r.job_id = ?'
            params.append(job_id)
        if reviewer_id:
            sql += ' AND r.reviewer_id = ?'
            params.append(reviewer_id)
        sql += ' ORDER BY r.id DESC'
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        for row in rows:
            row['is_hidden'] = bool(row.get('is_hidden'))
            row['moderation_status'] = row.get('moderation_status') or ('Hidden' if row['is_hidden'] else 'Visible')
        return rows


def _insert_audit_log_tx(
    cursor, actor_role: str, actor_id: str, action: str,
    target_type: str, target_id: str, reason: str = '',
    details: dict = None, ip_address: str = ''
):
    actor_name = None
    if actor_role == 'platform_admin' and actor_id:
        cursor.execute('SELECT name FROM platform_admins WHERE id = ?', (actor_id,))
        row = cursor.fetchone()
        if row:
            actor_name = row.get('name')
    details_str = json.dumps(details or {}, ensure_ascii=False) if details is not None else None
    cursor.execute('''
    INSERT INTO audit_logs (actor_role, actor_id, actor_name, action, target_type, target_id, reason, details_json, ip_address)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        str(actor_role or 'platform_admin'),
        str(actor_id or 'system'),
        actor_name,
        str(action),
        str(target_type),
        str(target_id),
        (str(reason or '').strip()[:400]) or None,
        details_str,
        (str(ip_address or '').strip()[:64]) or None,
    ))


def record_audit_log(
    actor_role: str, actor_id: str, action: str,
    target_type: str, target_id: str, reason: str = '',
    details: dict = None, ip_address: str = ''
):
    with db_transaction() as (conn, cursor):
        _insert_audit_log_tx(
            cursor, actor_role, actor_id, action,
            target_type, target_id, reason=reason,
            details=details, ip_address=ip_address
        )


def get_audit_logs(limit: int = 100, action: str = None, target_type: str = None) -> list:
    cap = max(1, min(500, int(limit or 100)))
    with db_transaction() as (conn, cursor):
        sql = 'SELECT * FROM audit_logs WHERE 1=1'
        params = []
        if action:
            sql += ' AND action = ?'
            params.append(action)
        if target_type:
            sql += ' AND target_type = ?'
            params.append(target_type)
        sql += ' ORDER BY id DESC LIMIT ?'
        params.append(cap)
        cursor.execute(sql, params)
        rows = cursor.fetchall()
        for r in rows:
            if r.get('details_json'):
                try:
                    r['details'] = json.loads(r['details_json'])
                except Exception:
                    r['details'] = {}
            else:
                r['details'] = {}
        return rows


def moderate_review(review_id: int, actor_role: str, actor_id: str, action: str, reason: str = '', ip_address: str = '') -> dict:
    if actor_role != 'platform_admin':
        raise PermissionError('Only platform administrators can moderate reviews.')
    clean_action = str(action or '').strip().lower()
    if clean_action not in ('hide', 'restore'):
        raise ValueError("action must be 'hide' or 'restore'.")
    clean_reason = str(reason or '').strip()[:300]
    if clean_action == 'hide' and not clean_reason:
        clean_reason = 'Moderated for policy violation'

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM reviews WHERE id = ?', (review_id,))
        rev = cursor.fetchone()
        if not rev:
            raise LookupError('Review not found.')

        hide_flag = 1 if clean_action == 'hide' else 0
        mod_stat = 'Hidden' if hide_flag else 'Visible'
        cursor.execute('''
        UPDATE reviews
        SET is_hidden = ?, moderation_status = ?, moderation_reason = ?,
            moderated_by = ?, moderated_at = ?, updated_at = ?
        WHERE id = ?
        ''', (hide_flag, mod_stat, clean_reason if hide_flag else None, actor_id, now_ts, now_ts, review_id))

        _recompute_target_rating(cursor, rev['target_type'], rev['target_id'])

        if hide_flag:
            rec_type = 'worker' if rev['reviewer_type'] == 'worker' else 'admin'
            _insert_notification(
                conn, cursor,
                rec_type, rev['reviewer_id'],
                'Review Moderated by Admin',
                f"Your review (#{review_id}) was hidden: {clean_reason}",
                notif_type='review_moderated',
                job_id=rev.get('job_id'),
                related_type='review',
                related_id=review_id,
                dedup_key=f"rev_mod:{review_id}:{mod_stat}"
            )

        _insert_audit_log_tx(
            cursor, actor_role, actor_id,
            f"review_{clean_action}", 'review', str(review_id),
            reason=clean_reason,
            details={'target_type': rev.get('target_type'), 'target_id': rev.get('target_id'), 'moderation_status': mod_stat},
            ip_address=ip_address
        )

        cursor.execute('SELECT * FROM reviews WHERE id = ?', (review_id,))
        out = cursor.fetchone()
        if out:
            out['is_hidden'] = bool(out.get('is_hidden'))
        return out


# --- DOCUMENT VERIFICATION OPERATIONS ---

def _sanitize_verification_doc(row: dict, include_internal: bool = False) -> dict:
    if not row:
        return None
    out = dict(row)
    if not include_internal:
        out.pop('stored_filename', None)
        out.pop('doc_number_hash', None)
        out.pop('file_sha256', None)
    return out


def submit_verification_document(
    owner_type: str,
    owner_id: str,
    doc_category: str,
    doc_type: str,
    original_filename: str,
    stored_filename: str,
    mime_type: str,
    file_size_bytes: int,
    file_sha256: str,
    doc_number_masked: str = '',
    doc_number_hash: str = None,
) -> dict:
    clean_owner_type = 'employer' if owner_type == 'admin' else str(owner_type or '').strip()
    if clean_owner_type not in ('worker', 'employer'):
        raise PermissionError('Only workers and employers can upload verification documents.')
    clean_cat = str(doc_category or '').strip().lower()
    if clean_cat not in document_service.ALLOWED_DOC_CATEGORIES:
        raise ValueError('Invalid doc_category. Allowed: identity, skill, business, profile_photo.')
    clean_type = str(doc_type or '').strip().lower()
    if clean_type not in document_service.ALLOWED_DOC_TYPES:
        raise ValueError('Invalid doc_type.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        if clean_owner_type == 'worker':
            cursor.execute('SELECT id, name FROM workers WHERE id = ?', (owner_id,))
        else:
            cursor.execute('SELECT id, name, company FROM employers WHERE id = ?', (owner_id,))
        owner = cursor.fetchone()
        if not owner:
            raise LookupError('Account profile not found. Complete registration first.')

        if conn.use_pg:
            cursor.execute('''
            INSERT INTO verification_documents (
                owner_type, owner_id, doc_category, doc_type, doc_number_masked, doc_number_hash,
                original_filename, stored_filename, mime_type, file_size_bytes, file_sha256,
                status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            RETURNING id
            ''', (
                clean_owner_type, owner_id, clean_cat, clean_type,
                doc_number_masked or None, doc_number_hash,
                original_filename, stored_filename, mime_type,
                int(file_size_bytes), file_sha256, now_ts
            ))
            doc_id = cursor.fetchone()['id']
        else:
            cursor.execute('''
            INSERT INTO verification_documents (
                owner_type, owner_id, doc_category, doc_type, doc_number_masked, doc_number_hash,
                original_filename, stored_filename, mime_type, file_size_bytes, file_sha256,
                status, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Pending', ?)
            ''', (
                clean_owner_type, owner_id, clean_cat, clean_type,
                doc_number_masked or None, doc_number_hash,
                original_filename, stored_filename, mime_type,
                int(file_size_bytes), file_sha256, now_ts
            ))
            doc_id = cursor.lastrowid

        cursor.execute('SELECT * FROM verification_documents WHERE id = ?', (doc_id,))
        return _sanitize_verification_doc(cursor.fetchone(), include_internal=False)


def get_verification_document_by_id(doc_id: int, include_internal: bool = False):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT d.*,
               CASE
                   WHEN d.owner_type = 'worker' THEN (SELECT w.name FROM workers w WHERE w.id = d.owner_id)
                   WHEN d.owner_type = 'employer' THEN (SELECT COALESCE(NULLIF(e.company, ''), e.name) FROM employers e WHERE e.id = d.owner_id)
                   ELSE d.owner_id
               END AS owner_name
        FROM verification_documents d
        WHERE d.id = ?
        ''', (doc_id,))
        return _sanitize_verification_doc(cursor.fetchone(), include_internal=include_internal)


def get_verification_documents(owner_type: str = None, owner_id: str = None, status: str = None, doc_category: str = None):
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT d.*,
               CASE
                   WHEN d.owner_type = 'worker' THEN (SELECT w.name FROM workers w WHERE w.id = d.owner_id)
                   WHEN d.owner_type = 'employer' THEN (SELECT COALESCE(NULLIF(e.company, ''), e.name) FROM employers e WHERE e.id = d.owner_id)
                   ELSE d.owner_id
               END AS owner_name,
               CASE
                   WHEN d.owner_type = 'worker' THEN (SELECT w.primary_category FROM workers w WHERE w.id = d.owner_id)
                   WHEN d.owner_type = 'employer' THEN (SELECT e.region FROM employers e WHERE e.id = d.owner_id)
                   ELSE NULL
               END AS owner_subtitle
        FROM verification_documents d
        WHERE 1=1
        '''
        params = []
        if owner_type:
            norm_ot = 'employer' if owner_type == 'admin' else owner_type
            sql += ' AND d.owner_type = ?'
            params.append(norm_ot)
        if owner_id:
            sql += ' AND d.owner_id = ?'
            params.append(owner_id)
        if status:
            sql += ' AND d.status = ?'
            params.append(status)
        if doc_category:
            sql += ' AND d.doc_category = ?'
            params.append(doc_category)
        sql += ' ORDER BY d.id DESC'
        cursor.execute(sql, params)
        return [_sanitize_verification_doc(r, include_internal=False) for r in cursor.fetchall()]


def review_verification_document(doc_id: int, actor_role: str, actor_id: str, decision: str, rejection_reason: str = '', ip_address: str = '') -> dict:
    if actor_role != 'platform_admin':
        raise PermissionError('Only platform administrators can verify or reject submitted documents.')
    clean_dec = str(decision or '').strip().title()
    if clean_dec not in ('Verified', 'Rejected', 'Pending'):
        raise ValueError("Decision must be 'Verified', 'Rejected', or 'Pending'.")
    clean_reason = str(rejection_reason or '').strip()[:400]
    if clean_dec == 'Rejected' and not clean_reason:
        raise ValueError('A rejection reason is required when rejecting a verification document.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM verification_documents WHERE id = ?', (doc_id,))
        doc = cursor.fetchone()
        if not doc:
            raise LookupError('Verification document not found.')

        cursor.execute('''
        UPDATE verification_documents
        SET status = ?, rejection_reason = ?, reviewed_by = ?, reviewed_at = ?, updated_at = ?
        WHERE id = ?
        ''', (
            clean_dec,
            clean_reason if clean_dec == 'Rejected' else None,
            actor_id, now_ts, now_ts, doc_id
        ))

        # Recompute verified badge for owner (requires at least one Verified identity/skill/business doc)
        cursor.execute('''
        SELECT COUNT(*) AS cnt FROM verification_documents
        WHERE owner_type = ? AND owner_id = ? AND status = 'Verified'
          AND doc_category IN ('identity', 'skill', 'business')
        ''', (doc['owner_type'], doc['owner_id']))
        has_verified_doc = int((cursor.fetchone() or {}).get('cnt') or 0) > 0
        badge_val = 1 if has_verified_doc else 0
        if doc['owner_type'] == 'worker':
            cursor.execute('UPDATE workers SET is_verified = ?, updated_at = ? WHERE id = ?', (badge_val, now_ts, doc['owner_id']))
            notif_target_type = 'worker'
        else:
            cursor.execute('UPDATE employers SET is_verified = ?, updated_at = ? WHERE id = ?', (badge_val, now_ts, doc['owner_id']))
            notif_target_type = 'admin'

        doc_label = doc['doc_type'].replace('_', ' ').title()
        if clean_dec == 'Verified':
            n_title = f"Document Verified: {doc_label}"
            n_msg = f"Your {doc_label} verification was approved. Your verified account badge is now active."
            n_type = 'verification_verified'
        elif clean_dec == 'Rejected':
            n_title = f"Document Rejected: {doc_label}"
            n_msg = f"Your {doc_label} verification was rejected: {clean_reason}"
            n_type = 'verification_rejected'
        else:
            n_title = f"Document Status Updated: {doc_label}"
            n_msg = f"Your {doc_label} verification status was reset to Pending."
            n_type = 'verification_pending'

        _insert_notification(
            conn, cursor,
            notif_target_type, doc['owner_id'],
            n_title, n_msg,
            notif_type=n_type,
            related_type='verification',
            related_id=doc_id,
            dedup_key=f"verif:{doc_id}:{clean_dec}:{now_ts}"
        )

        _insert_audit_log_tx(
            cursor, actor_role, actor_id,
            f"verification_{clean_dec.lower()}", 'verification_document', str(doc_id),
            reason=clean_reason,
            details={'owner_type': doc['owner_type'], 'owner_id': doc['owner_id'], 'doc_type': doc['doc_type']},
            ip_address=ip_address
        )

    return get_verification_document_by_id(doc_id, include_internal=False)


# --- ADMIN MODERATION: ACCOUNTS, REPORTED JOBS & SUSPICIOUS ACTIVITY ---

def moderate_account(
    target_type: str, target_id: str, action: str,
    actor_role: str, actor_id: str, reason: str = '', ip_address: str = ''
) -> dict:
    if actor_role != 'platform_admin':
        raise PermissionError('Only platform administrators can suspend or restore accounts.')
    clean_type = 'employer' if target_type == 'admin' else str(target_type or '').strip().lower()
    if clean_type not in ('worker', 'employer'):
        raise ValueError("target_type must be 'worker' or 'employer'.")
    clean_action = str(action or '').strip().lower()
    if clean_action not in ('suspend', 'restore'):
        raise ValueError("action must be 'suspend' or 'restore'.")
    clean_reason = str(reason or '').strip()[:400]
    if clean_action == 'suspend' and not clean_reason:
        raise ValueError('A clear reason is required when suspending an account.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    is_active_val = 0 if clean_action == 'suspend' else 1
    with db_transaction() as (conn, cursor):
        if clean_type == 'worker':
            cursor.execute('SELECT * FROM workers WHERE id = ?', (target_id,))
            acc = cursor.fetchone()
            if not acc:
                raise LookupError('Worker account not found.')
            cursor.execute('''
            UPDATE workers
            SET is_active = ?, suspended_reason = ?, suspended_at = ?, suspended_by = ?, updated_at = ?
            WHERE id = ?
            ''', (
                is_active_val,
                clean_reason if is_active_val == 0 else None,
                now_ts if is_active_val == 0 else None,
                actor_id if is_active_val == 0 else None,
                now_ts,
                target_id
            ))
            cursor.execute('SELECT * FROM workers WHERE id = ?', (target_id,))
            updated = redact_worker_for_viewer(_hydrate_worker(cursor.fetchone()), 'platform_admin')
            notif_role = 'worker'
        else:
            cursor.execute('SELECT * FROM employers WHERE id = ?', (target_id,))
            acc = cursor.fetchone()
            if not acc:
                raise LookupError('Employer account not found.')
            cursor.execute('''
            UPDATE employers
            SET is_active = ?, suspended_reason = ?, suspended_at = ?, suspended_by = ?, updated_at = ?
            WHERE id = ?
            ''', (
                is_active_val,
                clean_reason if is_active_val == 0 else None,
                now_ts if is_active_val == 0 else None,
                actor_id if is_active_val == 0 else None,
                now_ts,
                target_id
            ))
            if acc.get('mobile'):
                cursor.execute('''
                UPDATE admins
                SET is_active = ?, suspended_reason = ?, suspended_at = ?, suspended_by = ?, updated_at = ?
                WHERE mobile = ?
                ''', (
                    is_active_val,
                    clean_reason if is_active_val == 0 else None,
                    now_ts if is_active_val == 0 else None,
                    actor_id if is_active_val == 0 else None,
                    now_ts,
                    acc['mobile']
                ))
            cursor.execute('SELECT * FROM employers WHERE id = ?', (target_id,))
            updated = sanitize_account(cursor.fetchone())
            notif_role = 'admin'

        if is_active_val == 0:
            cursor.execute('UPDATE auth_sessions SET revoked = 1 WHERE role = ? AND user_id = ?', (clean_type, target_id))
            if acc.get('mobile'):
                cursor.execute('UPDATE auth_sessions SET revoked = 1 WHERE role = ? AND mobile = ?', (clean_type, acc['mobile']))
            n_title = 'Account Suspended by Platform Admin'
            n_msg = f"Your {clean_type} account was suspended: {clean_reason}"
            n_type = 'account_suspended'
        else:
            n_title = 'Account Restored by Platform Admin'
            n_msg = f"Your {clean_type} account has been restored and is now active."
            n_type = 'account_restored'

        _insert_notification(
            conn, cursor,
            notif_role, target_id,
            n_title, n_msg,
            notif_type=n_type,
            related_type=clean_type,
            related_id=target_id,
            dedup_key=f"acct_mod:{clean_type}:{target_id}:{clean_action}:{now_ts}"
        )

        _insert_audit_log_tx(
            cursor, actor_role, actor_id,
            f"account_{clean_action}", clean_type, target_id,
            reason=clean_reason,
            details={'name': acc.get('name'), 'company': acc.get('company'), 'new_is_active': is_active_val},
            ip_address=ip_address
        )
        return updated


def moderate_job(job_id: str, action: str, actor_role: str, actor_id: str, reason: str = '', ip_address: str = '') -> dict:
    if actor_role != 'platform_admin':
        raise PermissionError('Only platform administrators can moderate job postings.')
    clean_action = str(action or '').strip().lower()
    if clean_action not in ('suspend', 'restore'):
        raise ValueError("action must be 'suspend' or 'restore'.")
    clean_reason = str(reason or '').strip()[:400]
    if clean_action == 'suspend' and not clean_reason:
        raise ValueError('A clear reason is required when suspending a reported job.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    new_status = 'suspended' if clean_action == 'suspend' else 'open'
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        job = cursor.fetchone()
        if not job:
            raise LookupError('Job not found.')

        cursor.execute('''
        UPDATE jobs
        SET status = ?, moderation_reason = ?, moderated_by = ?, moderated_at = ?, updated_at = ?
        WHERE id = ?
        ''', (
            new_status,
            clean_reason if clean_action == 'suspend' else None,
            actor_id if clean_action == 'suspend' else None,
            now_ts if clean_action == 'suspend' else None,
            now_ts,
            job_id
        ))

        owner_id = job.get('employer_id') or job.get('admin_id')
        job_title = job.get('job_title') or job.get('work_type') or job_id
        if owner_id:
            if clean_action == 'suspend':
                n_title = f"Job Posting Suspended: {job_title}"
                n_msg = f"Job '{job_title}' ({job_id}) was suspended by Platform Admin: {clean_reason}"
            else:
                n_title = f"Job Posting Restored: {job_title}"
                n_msg = f"Job '{job_title}' ({job_id}) was restored to active status."
            _insert_notification(
                conn, cursor,
                'admin', owner_id,
                n_title, n_msg,
                notif_type='job_moderated',
                job_id=job_id,
                related_type='job',
                related_id=job_id,
                dedup_key=f"job_mod:{job_id}:{clean_action}:{now_ts}"
            )

        _insert_audit_log_tx(
            cursor, actor_role, actor_id,
            f"job_{clean_action}", 'job', job_id,
            reason=clean_reason,
            details={'job_title': job_title, 'owner_id': owner_id, 'new_status': new_status},
            ip_address=ip_address
        )

        cursor.execute('SELECT * FROM jobs WHERE id = ?', (job_id,))
        return _hydrate_job(cursor.fetchone())


def get_suspicious_activity_summary() -> dict:
    """Computes genuine database indicators of reported jobs, repeat complaints, and security lockouts."""
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT j.id, j.job_title, j.work_type, j.status, j.moderation_reason, j.employer_id,
               COALESCE(e.company, e.name) AS employer_name,
               COUNT(c.id) AS complaint_count,
               SUM(CASE WHEN c.status IN ('Submitted', 'Under Review', 'Open') THEN 1 ELSE 0 END) AS open_complaint_count
        FROM jobs j
        LEFT JOIN employers e ON COALESCE(j.employer_id, j.admin_id) = e.id
        LEFT JOIN complaints c ON c.job_id = j.id
        GROUP BY j.id, j.job_title, j.work_type, j.status, j.moderation_reason, j.employer_id, e.company, e.name
        HAVING COUNT(c.id) > 0 OR j.status = 'suspended'
        ORDER BY open_complaint_count DESC, complaint_count DESC
        ''')
        reported_jobs = cursor.fetchall()

        cursor.execute('''
        SELECT COALESCE(against_type, '') AS account_type,
               COALESCE(against_id, '') AS account_id,
               COUNT(*) AS complaint_count,
               SUM(CASE WHEN status IN ('Submitted', 'Under Review', 'Open') THEN 1 ELSE 0 END) AS open_count
        FROM complaints
        WHERE COALESCE(against_id, '') != ''
        GROUP BY against_type, against_id
        ORDER BY open_count DESC, complaint_count DESC
        ''')
        flagged_targets = cursor.fetchall()

        cursor.execute('''
        SELECT id, name, company, region, COALESCE(is_active, 1) AS is_active,
               suspended_reason, failed_login_attempts, locked_until
        FROM employers
        WHERE COALESCE(is_active, 1) = 0 OR COALESCE(failed_login_attempts, 0) >= 3 OR locked_until IS NOT NULL
        ORDER BY updated_at DESC
        ''')
        flagged_employers = cursor.fetchall()

        cursor.execute('''
        SELECT id, name, primary_category, COALESCE(is_active, 1) AS is_active, suspended_reason
        FROM workers
        WHERE COALESCE(is_active, 1) = 0
        ORDER BY updated_at DESC
        ''')
        suspended_workers = cursor.fetchall()

        return {
            'reported_jobs': reported_jobs,
            'flagged_targets': flagged_targets,
            'flagged_employers': flagged_employers,
            'suspended_workers': suspended_workers,
        }


# --- COMPLAINT SUBMISSION, EVIDENCE & TRACKING ---

COMPLAINT_STATUSES = ('Submitted', 'Under Review', 'Resolved', 'Rejected')


def _sanitize_evidence_row(row: dict, include_internal: bool = False) -> dict:
    if not row:
        return None
    out = dict(row)
    if not include_internal:
        out.pop('stored_filename', None)
        out.pop('file_sha256', None)
    return out


def _hydrate_complaints_list(cursor, rows: list, include_evidence: bool = True) -> list:
    if not rows:
        return []
    ev_by_cmp = {}
    if include_evidence:
        ids = [int(r['id']) for r in rows]
        placeholders = ', '.join('?' for _ in ids)
        cursor.execute(f'SELECT * FROM complaint_evidence WHERE complaint_id IN ({placeholders}) ORDER BY id ASC', ids)
        for ev in cursor.fetchall():
            cid = int(ev['complaint_id'])
            ev_by_cmp.setdefault(cid, []).append(_sanitize_evidence_row(ev, include_internal=False))

    out = []
    for r in rows:
        item = dict(r)
        if not item.get('complaint_code'):
            item['complaint_code'] = f"CMP-{100000 + int(item['id'])}"
        if item.get('status') == 'Open':
            item['display_status'] = 'Submitted'
        else:
            item['display_status'] = item.get('status') or 'Submitted'
        evs = ev_by_cmp.get(int(item['id']), [])
        item['evidence'] = evs
        item['evidence_count'] = len(evs)
        out.append(item)
    return out


def create_complaint(
    complainant_type: str, complainant_id: str, category: str, description: str,
    against_type: str = None, against_id: str = None, job_id: str = None,
    payment_id: int = None, wage_id: int = None,
    related_type: str = None, related_id: str = None
):
    clean_ctype = 'employer' if complainant_type == 'admin' else str(complainant_type or '').strip().lower()
    if clean_ctype not in ('worker', 'employer'):
        raise PermissionError('Only registered workers and employers can submit complaints.')
    if not complainant_id or str(complainant_id).startswith(('PENDING-', 'ONBOARD-')):
        raise PermissionError('Complete account registration before submitting a complaint.')

    clean_cat = str(category or '').strip()[:80]
    clean_desc = str(description or '').strip()[:1500]
    if not clean_cat or not clean_desc:
        raise ValueError('Complaint category and description are required.')

    clean_job_id = str(job_id).strip() if job_id else None
    clean_against_type = ('employer' if against_type == 'admin' else str(against_type).strip().lower()) if against_type else None
    clean_against_id = str(against_id).strip() if against_id else None
    clean_rel_type = str(related_type or '').strip().lower() or None
    clean_rel_id = str(related_id or '').strip() or None
    clean_pay_id = int(payment_id) if payment_id is not None and str(payment_id).strip() != '' else None
    clean_wage_id = int(wage_id) if wage_id is not None and str(wage_id).strip() != '' else None

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        if clean_ctype == 'worker':
            cursor.execute('SELECT id, name FROM workers WHERE id = ?', (complainant_id,))
        else:
            cursor.execute('SELECT id, name, company FROM employers WHERE id = ?', (complainant_id,))
        if not cursor.fetchone():
            raise LookupError('Complainant account profile not found.')

        # Validate linked payment/wage/job ownership so arbitrary unrelated records cannot be probed
        if clean_pay_id is not None:
            cursor.execute('SELECT * FROM payments WHERE id = ?', (clean_pay_id,))
            pay = cursor.fetchone()
            if not pay:
                raise LookupError('Referenced payment transaction not found.')
            if (clean_ctype == 'worker' and pay.get('worker_id') != complainant_id) or (clean_ctype == 'employer' and pay.get('employer_id') != complainant_id):
                raise PermissionError('You can only link your own payment transactions to a complaint.')
            clean_job_id = clean_job_id or pay.get('job_id')
            clean_wage_id = clean_wage_id or pay.get('wage_id')
            clean_rel_type = clean_rel_type or 'payment'
            clean_rel_id = clean_rel_id or (pay.get('transaction_ref') or f"PAY-{clean_pay_id}")
            if not clean_against_id:
                if clean_ctype == 'worker' and pay.get('employer_id'):
                    clean_against_type, clean_against_id = 'employer', pay.get('employer_id')
                elif clean_ctype == 'employer' and pay.get('worker_id'):
                    clean_against_type, clean_against_id = 'worker', pay.get('worker_id')

        if clean_wage_id is not None:
            cursor.execute('SELECT * FROM wages WHERE id = ?', (clean_wage_id,))
            wrow = cursor.fetchone()
            if not wrow:
                raise LookupError('Referenced wage record not found.')
            if (clean_ctype == 'worker' and wrow.get('worker_id') != complainant_id) or (clean_ctype == 'employer' and wrow.get('employer_id') != complainant_id):
                raise PermissionError('You can only link your own wage records to a complaint.')
            clean_job_id = clean_job_id or wrow.get('job_id')
            clean_rel_type = clean_rel_type or 'wage'
            clean_rel_id = clean_rel_id or str(clean_wage_id)
            if not clean_against_id:
                if clean_ctype == 'worker' and wrow.get('employer_id'):
                    clean_against_type, clean_against_id = 'employer', wrow.get('employer_id')
                elif clean_ctype == 'employer' and wrow.get('worker_id'):
                    clean_against_type, clean_against_id = 'worker', wrow.get('worker_id')

        if clean_job_id:
            cursor.execute('SELECT id, job_title, work_type, employer_id, admin_id FROM jobs WHERE id = ?', (clean_job_id,))
            jrow = cursor.fetchone()
            if not jrow:
                raise LookupError('Referenced job posting not found.')
            clean_rel_type = clean_rel_type or 'job'
            clean_rel_id = clean_rel_id or clean_job_id
            if not clean_against_id and clean_ctype == 'worker':
                emp_owner = jrow.get('employer_id') or jrow.get('admin_id')
                if emp_owner:
                    clean_against_type, clean_against_id = 'employer', emp_owner

        complaint_code = f"CMP-{secrets.randbelow(900000) + 100000}"
        for _ in range(5):
            cursor.execute('SELECT id FROM complaints WHERE complaint_code = ?', (complaint_code,))
            if not cursor.fetchone():
                break
            complaint_code = f"CMP-{secrets.randbelow(900000) + 100000}"

        params = (
            complaint_code, clean_ctype, complainant_id,
            clean_against_type, clean_against_id, clean_job_id,
            clean_rel_type, clean_rel_id, clean_pay_id, clean_wage_id,
            clean_cat, clean_desc, now_ts, now_ts
        )
        if conn.use_pg:
            cursor.execute('''
            INSERT INTO complaints (
                complaint_code, complainant_type, complainant_id, against_type, against_id,
                job_id, related_type, related_id, payment_id, wage_id,
                category, description, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Submitted', ?, ?)
            RETURNING id
            ''', params)
            cmp_id = cursor.fetchone()['id']
        else:
            cursor.execute('''
            INSERT INTO complaints (
                complaint_code, complainant_type, complainant_id, against_type, against_id,
                job_id, related_type, related_id, payment_id, wage_id,
                category, description, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Submitted', ?, ?)
            ''', params)
            cmp_id = cursor.lastrowid

        notif_role = 'worker' if clean_ctype == 'worker' else 'admin'
        _insert_notification(
            conn, cursor,
            notif_role, complainant_id,
            f"Complaint Submitted: {complaint_code}",
            f"Your complaint ({clean_cat}) has been submitted and queued for review.",
            notif_type='complaint_submitted',
            job_id=clean_job_id,
            related_type='complaint',
            related_id=complaint_code,
            dedup_key=f"cmp_sub:{cmp_id}"
        )

    return get_complaint_by_id(cmp_id)


def attach_complaint_evidence(
    complaint_id: int, uploader_type: str, uploader_id: str,
    original_filename: str, stored_filename: str,
    mime_type: str, file_size_bytes: int, file_sha256: str,
    caption: str = ''
) -> dict:
    clean_utype = 'employer' if uploader_type == 'admin' else str(uploader_type or '').strip().lower()
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM complaints WHERE id = ?', (complaint_id,))
        cmp_row = cursor.fetchone()
        if not cmp_row:
            raise LookupError('Complaint not found.')

        is_owner = (cmp_row.get('complainant_type') == clean_utype and cmp_row.get('complainant_id') == uploader_id)
        if not (clean_utype == 'platform_admin' or is_owner):
            raise PermissionError('Only the complaint submitter or a platform administrator can upload supporting evidence.')

        if cmp_row.get('status') in ('Resolved', 'Rejected') and clean_utype != 'platform_admin':
            raise ValueError('Cannot attach new evidence after a complaint has been Resolved or Rejected.')

        clean_cap = str(caption or '').strip()[:250] or None
        if conn.use_pg:
            cursor.execute('''
            INSERT INTO complaint_evidence (
                complaint_id, uploader_type, uploader_id, original_filename, stored_filename,
                mime_type, file_size_bytes, file_sha256, caption
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            RETURNING id
            ''', (complaint_id, clean_utype, uploader_id, original_filename, stored_filename, mime_type, int(file_size_bytes), file_sha256, clean_cap))
            ev_id = cursor.fetchone()['id']
        else:
            cursor.execute('''
            INSERT INTO complaint_evidence (
                complaint_id, uploader_type, uploader_id, original_filename, stored_filename,
                mime_type, file_size_bytes, file_sha256, caption
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (complaint_id, clean_utype, uploader_id, original_filename, stored_filename, mime_type, int(file_size_bytes), file_sha256, clean_cap))
            ev_id = cursor.lastrowid

        cursor.execute('UPDATE complaints SET updated_at = ? WHERE id = ?', (now_ts, complaint_id))
        cursor.execute('SELECT * FROM complaint_evidence WHERE id = ?', (ev_id,))
        return _sanitize_evidence_row(cursor.fetchone(), include_internal=False)


def get_complaint_evidence_by_id(evidence_id: int, include_internal: bool = False):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT ev.*, c.complainant_type, c.complainant_id
        FROM complaint_evidence ev
        JOIN complaints c ON ev.complaint_id = c.id
        WHERE ev.id = ?
        ''', (evidence_id,))
        return _sanitize_evidence_row(cursor.fetchone(), include_internal=include_internal)


def get_complaint_by_id(complaint_id: int, include_evidence: bool = True):
    with db_transaction() as (conn, cursor):
        cursor.execute('''
        SELECT c.*,
               CASE
                   WHEN c.complainant_type = 'worker' THEN (SELECT w.name FROM workers w WHERE w.id = c.complainant_id)
                   WHEN c.complainant_type = 'employer' THEN (SELECT COALESCE(NULLIF(e.company, ''), e.name) FROM employers e WHERE e.id = c.complainant_id)
                   ELSE c.complainant_id
               END AS complainant_name,
               (SELECT COALESCE(NULLIF(j.job_title, ''), j.work_type) FROM jobs j WHERE j.id = c.job_id) AS job_title,
               (SELECT p.transaction_ref FROM payments p WHERE p.id = c.payment_id) AS payment_ref
        FROM complaints c
        WHERE c.id = ?
        ''', (complaint_id,))
        row = cursor.fetchone()
        if not row:
            return None
        return _hydrate_complaints_list(cursor, [row], include_evidence=include_evidence)[0]


def get_complaints(status: str = None, complainant_type: str = None, complainant_id: str = None, job_id: str = None):
    with db_transaction() as (conn, cursor):
        sql = '''
        SELECT c.*,
               CASE
                   WHEN c.complainant_type = 'worker' THEN (SELECT w.name FROM workers w WHERE w.id = c.complainant_id)
                   WHEN c.complainant_type = 'employer' THEN (SELECT COALESCE(NULLIF(e.company, ''), e.name) FROM employers e WHERE e.id = c.complainant_id)
                   ELSE c.complainant_id
               END AS complainant_name,
               (SELECT COALESCE(NULLIF(j.job_title, ''), j.work_type) FROM jobs j WHERE j.id = c.job_id) AS job_title,
               (SELECT p.transaction_ref FROM payments p WHERE p.id = c.payment_id) AS payment_ref
        FROM complaints c
        WHERE 1=1
        '''
        params = []
        if status:
            if status == 'Submitted':
                sql += " AND c.status IN ('Submitted', 'Open')"
            else:
                sql += ' AND c.status = ?'
                params.append(status)
        if complainant_type:
            ct = 'employer' if complainant_type == 'admin' else complainant_type
            sql += ' AND c.complainant_type = ?'
            params.append(ct)
        if complainant_id:
            sql += ' AND c.complainant_id = ?'
            params.append(complainant_id)
        if job_id:
            sql += ' AND c.job_id = ?'
            params.append(job_id)
        sql += ' ORDER BY c.id DESC'
        cursor.execute(sql, params)
        return _hydrate_complaints_list(cursor, cursor.fetchall(), include_evidence=True)


def update_complaint_status(
    complaint_id: int, new_status: str, resolution_notes: str,
    actor_role: str, actor_id: str, ip_address: str = ''
):
    if actor_role != 'platform_admin':
        raise PermissionError('Only platform administrators can review, resolve, or reject complaints.')
    clean_status = str(new_status or '').strip()
    if clean_status not in COMPLAINT_STATUSES:
        raise ValueError(f"Invalid complaint status. Allowed: {', '.join(COMPLAINT_STATUSES)}")
    clean_notes = str(resolution_notes or '').strip()[:1000]
    if clean_status in ('Resolved', 'Rejected') and not clean_notes:
        raise ValueError('Resolution notes are required when resolving or rejecting a complaint.')

    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM complaints WHERE id = ?', (complaint_id,))
        existing = cursor.fetchone()
        if not existing:
            return None

        resolved_at = now_ts if clean_status in ('Resolved', 'Rejected') else None
        resolved_by = actor_id if clean_status in ('Resolved', 'Rejected') else existing.get('resolved_by')
        cursor.execute('''
        UPDATE complaints
        SET status = ?, resolution_notes = ?, resolved_by = ?, resolved_at = ?, updated_at = ?
        WHERE id = ?
        ''', (clean_status, clean_notes or existing.get('resolution_notes'), resolved_by, resolved_at, now_ts, complaint_id))

        code = existing.get('complaint_code') or f"CMP-{100000 + int(complaint_id)}"
        notif_role = 'worker' if existing.get('complainant_type') == 'worker' else 'admin'
        note_snippet = f" — Note: {clean_notes[:180]}" if clean_notes else ''
        _insert_notification(
            conn, cursor,
            notif_role, existing['complainant_id'],
            f"Complaint {code}: {clean_status}",
            f"Status updated to {clean_status}{note_snippet}",
            notif_type='complaint_updated',
            job_id=existing.get('job_id'),
            related_type='complaint',
            related_id=code,
            dedup_key=f"cmp_upd:{complaint_id}:{clean_status}:{now_ts}"
        )

        _insert_audit_log_tx(
            cursor, actor_role, actor_id,
            f"complaint_{clean_status.lower().replace(' ', '_')}",
            'complaint', code,
            reason=clean_notes,
            details={'complaint_id': complaint_id, 'previous_status': existing.get('status'), 'new_status': clean_status},
            ip_address=ip_address
        )

    return get_complaint_by_id(complaint_id)


def resolve_complaint(complaint_id: int, resolution_notes: str, resolved_by: str, status: str = 'Resolved', ip_address: str = ''):
    return update_complaint_status(
        complaint_id, status or 'Resolved', resolution_notes,
        actor_role='platform_admin', actor_id=resolved_by, ip_address=ip_address
    )


# --- NOTIFICATION & BROADCAST OPERATIONS ---

def create_notification(
    recipient_type: str, recipient_id: str, title: str, message: str,
    notif_type: str = 'system', job_id: str = None, related_type: str = None,
    related_id: str = None, dedup_key: str = None,
    delivery_channel: str = 'in_app', delivery_status: str = 'delivered',
    retry_count: int = 0, last_error: str = None
):
    with db_transaction() as (conn, cursor):
        return _insert_notification(
            conn, cursor,
            recipient_type, recipient_id, title, message,
            notif_type=notif_type, job_id=job_id,
            related_type=related_type, related_id=related_id,
            dedup_key=dedup_key, delivery_channel=delivery_channel,
            delivery_status=delivery_status, retry_count=retry_count,
            last_error=last_error
        )


def _notif_type_clause(recipient_type: str):
    if recipient_type in ('employer', 'admin'):
        return "recipient_type IN ('admin', 'employer', 'all')", []
    if recipient_type == 'worker':
        return "recipient_type IN ('worker', 'all')", []
    return "(recipient_type = ? OR recipient_type = 'all')", [recipient_type]


def get_notifications(recipient_type: str = 'admin', recipient_id: str = None, since_id: int = 0, unread_only: bool = False, limit: int = 50):
    with db_transaction() as (conn, cursor):
        type_sql, params = _notif_type_clause(recipient_type)
        sql = f"SELECT * FROM notifications WHERE {type_sql} AND id > ?"
        params.append(int(since_id or 0))
        if recipient_id:
            sql += " AND (recipient_id = ? OR recipient_id = 'all')"
            params.append(str(recipient_id))
        if unread_only:
            sql += " AND is_read = 0"
        order = "ORDER BY id ASC" if int(since_id or 0) > 0 else "ORDER BY id DESC"
        sql += f" {order} LIMIT ?"
        params.append(max(1, min(200, int(limit or 50))))
        cursor.execute(sql, params)
        return cursor.fetchall()


def get_unread_notification_count(recipient_type: str, recipient_id: str = None) -> int:
    with db_transaction() as (conn, cursor):
        type_sql, params = _notif_type_clause(recipient_type)
        sql = f"SELECT COUNT(*) AS cnt FROM notifications WHERE {type_sql} AND is_read = 0"
        if recipient_id:
            sql += " AND (recipient_id = ? OR recipient_id = 'all')"
            params.append(str(recipient_id))
        cursor.execute(sql, params)
        row = cursor.fetchone()
        return int(row['cnt']) if row else 0


def mark_notification_read(notif_id: int, recipient_type: str = None, recipient_id: str = None) -> bool:
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM notifications WHERE id = ?', (notif_id,))
        row = cursor.fetchone()
        if not row:
            return False
        if recipient_id and row.get('recipient_id') not in (str(recipient_id), 'all'):
            raise PermissionError('You can only manage your own notifications.')
        if recipient_type:
            allowed_types = {'admin', 'employer', 'all'} if recipient_type in ('admin', 'employer') else {recipient_type, 'all'}
            if row.get('recipient_type') not in allowed_types:
                raise PermissionError('You can only manage your own notifications.')
        cursor.execute('UPDATE notifications SET is_read = 1, read_at = COALESCE(read_at, ?) WHERE id = ?', (now_ts, notif_id))
        return True


def mark_all_notifications_read(recipient_type: str = 'admin', recipient_id: str = None):
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    with db_transaction() as (conn, cursor):
        type_sql, params = _notif_type_clause(recipient_type)
        sql = f"UPDATE notifications SET is_read = 1, read_at = COALESCE(read_at, ?) WHERE {type_sql} AND is_read = 0"
        full_params = [now_ts] + params
        if recipient_id:
            sql += " AND (recipient_id = ? OR recipient_id = 'all')"
            full_params.append(str(recipient_id))
        cursor.execute(sql, full_params)


def check_and_send_upcoming_job_reminders(hours_ahead: int = 24, employer_id: str = None) -> list:
    """Finds open/live jobs approaching within hours_ahead and emits deduplicated employer & worker reminders."""
    now = datetime.now()
    horizon = now + timedelta(hours=max(1, int(hours_ahead or 24)))
    created = []
    ext_targets = []

    with db_transaction() as (conn, cursor):
        sql = "SELECT * FROM jobs WHERE status NOT IN ('closed', 'completed') AND COALESCE(schedule_reminder_sent, 0) = 0"
        params = []
        if employer_id:
            sql += " AND (employer_id = ? OR admin_id = ?)"
            params.extend([employer_id, employer_id])
        cursor.execute(sql, params)
        jobs = cursor.fetchall()

        for job in jobs:
            date_str = (job.get('work_date') or '').strip()
            time_str = (job.get('start_time') or '8:00 AM').strip()
            if not date_str:
                continue
            parsed_dt = None
            for fmt in ('%Y-%m-%d %I:%M %p', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
                try:
                    parsed_dt = datetime.strptime(f"{date_str} {time_str}".strip() if ('%H' in fmt or '%I' in fmt) else date_str, fmt)
                    break
                except ValueError:
                    continue
            if not parsed_dt:
                continue
            if not (now - timedelta(hours=1) <= parsed_dt <= horizon):
                continue

            job_id = job['id']
            job_title = job.get('job_title') or job.get('work_type') or 'Job'
            emp_id = job.get('employer_id') or job.get('admin_id') or 'all'
            n_emp = _insert_notification(
                conn, cursor,
                'admin', emp_id,
                f"Upcoming Shift Reminder: {job_title}",
                f"'{job_title}' at {job.get('site_address') or ''} is scheduled for {date_str} at {time_str}.",
                notif_type='job_reminder',
                job_id=job_id,
                related_type='job',
                related_id=job_id,
                dedup_key=f"job_reminder:{job_id}"
            )
            created.append(n_emp)
            cursor.execute('UPDATE jobs SET schedule_reminder_sent = 1 WHERE id = ?', (job_id,))

            if emp_id and emp_id != 'all':
                cursor.execute('SELECT mobile, sms_notifications_consent, whatsapp_notifications_consent FROM employers WHERE id = ?', (emp_id,))
                emp = cursor.fetchone()
                if emp and (emp.get('sms_notifications_consent') or emp.get('whatsapp_notifications_consent')):
                    ext_targets.append({
                        'mobile': emp.get('mobile'),
                        'title': n_emp['title'],
                        'message': n_emp['message'],
                        'sms_notifications_consent': bool(emp.get('sms_notifications_consent')),
                        'whatsapp_notifications_consent': bool(emp.get('whatsapp_notifications_consent')),
                    })

            # Also notify accepted workers if not yet reminded
            cursor.execute('''
            SELECT w.id, w.mobile, w.sms_notifications_consent, w.whatsapp_notifications_consent
            FROM applications a
            JOIN workers w ON a.worker_id = w.id
            WHERE a.job_id = ? AND a.status IN ('Accepted', 'Confirmed')
            ''', (job_id,))
            for w in cursor.fetchall():
                nw = _insert_notification(
                    conn, cursor,
                    'worker', w['id'],
                    f"Shift Reminder: {job_title}",
                    f"Reminder: '{job_title}' starts on {date_str} at {time_str} ({job.get('site_address')}).",
                    notif_type='job_reminder',
                    job_id=job_id,
                    related_type='job',
                    related_id=job_id,
                    dedup_key=f"worker_reminder:{job_id}:{w['id']}"
                )
                created.append(nw)

    _dispatch_consented_external_for_targets(ext_targets)
    return created


def retry_notification_delivery(notif_id: int, actor_role: str = 'platform_admin', actor_id: str = None) -> dict:
    """Retries failed SMS/WhatsApp external delivery for a notification with consent verification and retry tracking."""
    with db_transaction() as (conn, cursor):
        cursor.execute('SELECT * FROM notifications WHERE id = ?', (notif_id,))
        notif = cursor.fetchone()
        if not notif:
            raise LookupError('Notification not found')
        if actor_role != 'platform_admin' and actor_id and notif.get('recipient_id') not in (actor_id, 'all'):
            raise PermissionError('You can only retry your own notifications.')
        channel = notif.get('delivery_channel') or 'in_app'
        if channel not in ('sms', 'whatsapp'):
            return {'success': True, 'notification': notif, 'note': 'In-app notification already delivered.'}

        mobile = None
        consented = False
        if notif.get('recipient_type') == 'worker':
            cursor.execute('SELECT mobile, sms_notifications_consent, whatsapp_notifications_consent FROM workers WHERE id = ?', (notif.get('recipient_id'),))
            rec = cursor.fetchone()
        else:
            cursor.execute('SELECT mobile, sms_notifications_consent, whatsapp_notifications_consent FROM employers WHERE id = ?', (notif.get('recipient_id'),))
            rec = cursor.fetchone()
        if rec:
            mobile = rec.get('mobile')
            consented = bool(rec.get('sms_notifications_consent') if channel == 'sms' else rec.get('whatsapp_notifications_consent'))

    dispatch = sms_service.dispatch_external_notification(channel, mobile or '', notif['title'], notif['message'], user_consented=consented, max_retries=1)
    now_ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    new_retry_count = int(notif.get('retry_count') or 0) + int(dispatch.get('attempts') or 1)
    new_status = dispatch.get('status') or ('sent' if dispatch.get('delivered') else 'failed')
    with db_transaction() as (conn, cursor):
        cursor.execute(
            'UPDATE notifications SET delivery_status = ?, retry_count = ?, last_error = ?, next_retry_at = ? WHERE id = ?',
            (new_status, new_retry_count, dispatch.get('error'), None if dispatch.get('delivered') else now_ts, notif_id)
        )
        cursor.execute('SELECT * FROM notifications WHERE id = ?', (notif_id,))
        updated = cursor.fetchone()
    return {'success': bool(dispatch.get('delivered')), 'dispatch': dispatch, 'notification': updated}


# --- REAL DATABASE DASHBOARD METRICS ---

def _parse_numeric_wage(val) -> float:
    nums = re.findall(r'\d+(?:\.\d+)?', str(val or ''))
    return float(nums[0]) if nums else 0.0


def _compute_next_job_schedule(job_rows: list):
    now = datetime.now()
    earliest_dt = None
    earliest_job = None

    for job in job_rows:
        date_str = (job.get('work_date') or '').strip()
        time_str = (job.get('start_time') or '8:00 AM').strip()
        if not date_str:
            continue
        parsed_dt = None
        for fmt in ('%Y-%m-%d %I:%M %p', '%Y-%m-%d %H:%M', '%Y-%m-%d'):
            try:
                parsed_dt = datetime.strptime(f"{date_str} {time_str}".strip() if '%H' in fmt or '%I' in fmt else date_str, fmt)
                break
            except ValueError:
                continue
        if parsed_dt and parsed_dt >= now:
            if earliest_dt is None or parsed_dt < earliest_dt:
                earliest_dt = parsed_dt
                earliest_job = job

    if not earliest_dt:
        return None, None, 0, None

    delta_sec = max(0, int((earliest_dt - now).total_seconds()))
    return (
        earliest_dt.strftime('%Y-%m-%d %I:%M %p'),
        delta_sec // 3600,
        delta_sec,
        earliest_job
    )


def get_dashboard_stats(employer_id: str = None):
    with db_transaction() as (conn, cursor):
        if employer_id:
            cursor.execute(
                "SELECT COUNT(*) AS count FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed') AND (employer_id = ? OR admin_id = ?)",
                (employer_id, employer_id)
            )
            active_jobs = cursor.fetchone()['count']

            cursor.execute(
                "SELECT COUNT(*) AS count FROM jobs WHERE status = 'completed' AND (employer_id = ? OR admin_id = ?)",
                (employer_id, employer_id)
            )
            completed_jobs = cursor.fetchone()['count']

            cursor.execute(
                "SELECT COUNT(DISTINCT district) AS count FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed') AND COALESCE(district, '') != '' AND (employer_id = ? OR admin_id = ?)",
                (employer_id, employer_id)
            )
            active_regions = cursor.fetchone()['count']

            cursor.execute('''
            SELECT COUNT(*) AS count FROM applications a
            JOIN jobs j ON a.job_id = j.id
            WHERE a.status IN ('Accepted', 'Confirmed') AND (j.employer_id = ? OR j.admin_id = ?)
            ''', (employer_id, employer_id))
            confirmed_assignments = cursor.fetchone()['count']

            cursor.execute('''
            SELECT COUNT(*) AS count FROM applications a
            JOIN jobs j ON a.job_id = j.id
            WHERE a.status IN ('Applied', 'Pending') AND (j.employer_id = ? OR j.admin_id = ?)
            ''', (employer_id, employer_id))
            pending_apps = cursor.fetchone()['count']

            cursor.execute(
                "SELECT id, work_type, job_title, work_date, start_time, district, radius FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed') AND (employer_id = ? OR admin_id = ?)",
                (employer_id, employer_id)
            )
            active_job_rows = cursor.fetchall()

            cursor.execute(
                "SELECT COUNT(*) AS count FROM notifications WHERE recipient_type IN ('admin', 'employer', 'all') AND (recipient_id = ? OR recipient_id = 'all') AND is_read = 0",
                (employer_id,)
            )
            unread_admin_notifications = cursor.fetchone()['count']
        else:
            cursor.execute("SELECT COUNT(*) AS count FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed')")
            active_jobs = cursor.fetchone()['count']

            cursor.execute("SELECT COUNT(*) AS count FROM jobs WHERE status = 'completed'")
            completed_jobs = cursor.fetchone()['count']

            cursor.execute("SELECT COUNT(DISTINCT district) AS count FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed') AND COALESCE(district, '') != ''")
            active_regions = cursor.fetchone()['count']

            cursor.execute("SELECT COUNT(*) AS count FROM applications WHERE status IN ('Accepted', 'Confirmed')")
            confirmed_assignments = cursor.fetchone()['count']

            cursor.execute("SELECT COUNT(*) AS count FROM applications WHERE status IN ('Applied', 'Pending')")
            pending_apps = cursor.fetchone()['count']

            cursor.execute("SELECT id, work_type, job_title, work_date, start_time, district, radius FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed')")
            active_job_rows = cursor.fetchall()

            cursor.execute("SELECT COUNT(*) AS count FROM notifications WHERE recipient_type IN ('admin', 'employer', 'all') AND is_read = 0")
            unread_admin_notifications = cursor.fetchone()['count']

        cursor.execute('SELECT COUNT(*) AS count FROM workers')
        total_workers = cursor.fetchone()['count']

        cursor.execute('SELECT COUNT(*) AS count FROM employers')
        total_employers = cursor.fetchone()['count']

        cursor.execute("SELECT daily_wage FROM jobs WHERE status NOT IN ('closed', 'completed', 'suspended', 'removed')")
        wage_vals = [_parse_numeric_wage(r['daily_wage']) for r in cursor.fetchall()]
        wage_vals = [w for w in wage_vals if w > 0]
        if not wage_vals:
            cursor.execute("SELECT wage FROM workers")
            wage_vals = [_parse_numeric_wage(r['wage']) for r in cursor.fetchall()]
            wage_vals = [w for w in wage_vals if w > 0]
        avg_daily_wage = round(sum(wage_vals) / len(wage_vals)) if wage_vals else 0

        next_job_at, hours_to_next_job, seconds_to_next_job, next_job = _compute_next_job_schedule(active_job_rows)

        cursor.execute("SELECT COUNT(*) AS count FROM wages WHERE status != 'Paid'")
        unpaid_wages_count = cursor.fetchone()['count']

        cursor.execute("SELECT COUNT(*) AS count FROM complaints WHERE status IN ('Submitted', 'Under Review', 'Open')")
        open_complaints_count = cursor.fetchone()['count']

        cursor.execute("SELECT COUNT(*) AS count FROM verification_documents WHERE status = 'Pending'")
        pending_verifications_count = cursor.fetchone()['count']

        cursor.execute("SELECT COUNT(*) AS count FROM workers WHERE COALESCE(is_active, 1) = 0")
        suspended_workers_count = cursor.fetchone()['count']

        cursor.execute("SELECT COUNT(*) AS count FROM employers WHERE COALESCE(is_active, 1) = 0")
        suspended_employers_count = cursor.fetchone()['count']

        cursor.execute("SELECT COUNT(*) AS count FROM jobs WHERE status = 'suspended'")
        suspended_jobs_count = cursor.fetchone()['count']

        return {
            'active_jobs': active_jobs,
            'completed_jobs': completed_jobs,
            'total_workers': total_workers,
            'total_employers': total_employers,
            'active_regions': active_regions,
            'confirmed_assignments': confirmed_assignments,
            'accepted_applications': confirmed_assignments,
            'pending_applications': pending_apps,
            'avg_daily_wage': avg_daily_wage,
            'next_job_at': next_job_at,
            'next_job_radius': next_job.get('radius') if next_job else None,
            'hours_to_next_job': hours_to_next_job,
            'seconds_to_next_job': seconds_to_next_job,
            'unpaid_wages_count': unpaid_wages_count,
            'open_complaints_count': open_complaints_count,
            'pending_verifications_count': pending_verifications_count,
            'suspended_workers_count': suspended_workers_count,
            'suspended_employers_count': suspended_employers_count,
            'suspended_jobs_count': suspended_jobs_count,
            'unread_admin_notifications': unread_admin_notifications,
        }


# --- BACKUP, RECOVERY & MAINTENANCE ---

def export_backup(filepath: str = None) -> dict:
    """Exports all tables into a consistent JSON snapshot for disaster recovery."""
    init_db()
    if not filepath:
        backup_dir = os.environ.get('BACKUP_DIR', DEFAULT_BACKUP_DIR)
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
        filepath = os.path.join(backup_dir, f'labourlink_backup_{stamp}.json')

    snapshot = {
        'created_at_utc': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
        'engine': 'PostgreSQL' if is_postgres() else 'SQLite',
        'tables': {}
    }

    with db_transaction() as (conn, cursor):
        for table in ALL_TABLES_EXPORT_ORDER:
            if _table_exists(conn, table):
                cursor.execute(f'SELECT * FROM {table}')
                snapshot['tables'][table] = cursor.fetchall()

    parent = os.path.dirname(os.path.abspath(filepath))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)

    with open(filepath, 'w', encoding='utf-8') as f:
        json.dump(snapshot, f, indent=2, ensure_ascii=False)

    # Also copy SQLite file directly if running SQLite on disk
    sqlite_snapshot = None
    if not is_postgres() and os.path.isfile(get_sqlite_path()):
        sqlite_snapshot = f"{filepath}.sqlite3"
        shutil.copy2(get_sqlite_path(), sqlite_snapshot)

    counts = {t: len(rows) for t, rows in snapshot['tables'].items()}
    return {
        'success': True,
        'filepath': filepath,
        'sqlite_snapshot': sqlite_snapshot,
        'counts': counts
    }


def restore_backup(filepath: str) -> dict:
    """Safely restores records from a JSON backup inside an atomic transaction without duplicates."""
    init_db()
    with open(filepath, 'r', encoding='utf-8') as f:
        snapshot = json.load(f)

    tables_data = snapshot.get('tables', {})
    restored_counts = {}

    with db_transaction() as (conn, cursor):
        for table in ALL_TABLES_EXPORT_ORDER:
            rows = tables_data.get(table, [])
            if not rows or not _table_exists(conn, table):
                restored_counts[table] = 0
                continue

            valid_cols = _get_table_columns(conn, table)
            inserted = 0
            for row in rows:
                cols = [c for c in row.keys() if c in valid_cols]
                if not cols:
                    continue
                placeholders = ', '.join('?' for _ in cols)
                col_list = ', '.join(cols)
                vals = [row[c] for c in cols]
                cursor.execute(
                    f'INSERT INTO {table} ({col_list}) VALUES ({placeholders}) ON CONFLICT DO NOTHING',
                    vals
                )
                inserted += 1
            restored_counts[table] = inserted

        # Keep PostgreSQL SERIAL sequences ahead of restored IDs
        if conn.use_pg:
            for tbl in SERIAL_ID_TABLES:
                if _table_exists(conn, tbl):
                    cursor.execute(
                        f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), COALESCE((SELECT MAX(id) FROM {tbl}), 1), (SELECT COUNT(*) > 0 FROM {tbl}))"
                    )

    return {'success': True, 'restored_counts': restored_counts}


def get_table_counts() -> dict:
    """Returns exact row counts for all schema tables without exposing record contents."""
    counts = {}
    with db_transaction() as (conn, cursor):
        for table in ALL_TABLES_EXPORT_ORDER + ['auth_sessions', 'rate_limits', 'schema_migrations']:
            if _table_exists(conn, table):
                cursor.execute(f'SELECT COUNT(*) AS cnt FROM {table}')
                counts[table] = int((cursor.fetchone() or {}).get('cnt') or 0)
    return counts


def clear_all_data(keep_admins: bool = False):
    """Clears all operational records in FK-safe order and resets auto-increment sequences while preserving schema."""
    delete_order = [
        'auth_sessions', 'rate_limits', 'otps', 'audit_logs', 'notifications',
        'messages', 'complaint_evidence', 'complaints', 'reviews',
        'verification_documents', 'payment_webhook_events', 'payments', 'wages',
        'attendance', 'attendance_qr_tokens', 'applications', 'job_invitations',
        'jobs', 'workers'
    ]
    with db_transaction() as (conn, cursor):
        for table in delete_order:
            if _table_exists(conn, table):
                cursor.execute(f'DELETE FROM {table}')
        if not keep_admins:
            for tbl in ['employers', 'admins', 'platform_admins']:
                if _table_exists(conn, tbl):
                    cursor.execute(f'DELETE FROM {tbl}')

        # Reset sequences / auto-increment counters cleanly
        if conn.use_pg:
            for tbl in SERIAL_ID_TABLES:
                if _table_exists(conn, tbl):
                    cursor.execute(
                        f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), 1, false)"
                    )
        else:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'")
            if cursor.fetchone():
                cursor.execute('DELETE FROM sqlite_sequence')


if __name__ == '__main__':
    import sys
    import getpass
    init_db()
    if '--counts' in sys.argv:
        print(json.dumps(get_table_counts(), indent=2))
    elif '--reset-data' in sys.argv:
        if '--yes-reset-all-data' not in sys.argv:
            raise SystemExit("Refusing reset without confirmation flag: --yes-reset-all-data")
        bkp = export_backup()
        print(f"Pre-reset backup saved to {bkp['filepath']} ({bkp['counts']})")
        clear_all_data(keep_admins=('--keep-admins' in sys.argv))
        print("All application data cleared and sequences reset cleanly; schema and migrations preserved.")
        print("Post-reset counts:", json.dumps(get_table_counts(), indent=2))
    elif '--clear' in sys.argv:
        keep_admins = '--keep-admins' in sys.argv
        clear_all_data(keep_admins=keep_admins)
        print(f"Cleared database records (keep_admins={keep_admins}).")
    elif '--backup' in sys.argv:
        idx = sys.argv.index('--backup')
        out_path = sys.argv[idx + 1] if idx + 1 < len(sys.argv) and not sys.argv[idx + 1].startswith('--') else None
        res = export_backup(out_path)
        print(f"Backup exported to {res['filepath']}: {res['counts']}")
    elif '--restore' in sys.argv:
        idx = sys.argv.index('--restore')
        if idx + 1 >= len(sys.argv):
            raise SystemExit("Usage: python database.py --restore <backup.json>")
        res = restore_backup(sys.argv[idx + 1])
        print(f"Backup restored: {res['restored_counts']}")
    elif '--setup-admin' in sys.argv:
        if count_platform_admins() > 0:
            raise SystemExit("Platform administrator already exists. One-time setup is closed.")
        idx = sys.argv.index('--setup-admin')
        if idx + 2 < len(sys.argv) and not sys.argv[idx + 1].startswith('--'):
            pa_name = sys.argv[idx + 1]
            pa_mobile = sys.argv[idx + 2]
        else:
            pa_name = input("Platform Admin Full Name: ").strip()
            pa_mobile = input("Platform Admin 10-digit Mobile: ").strip()
        pa_pwd = getpass.getpass("Platform Admin Password (8+ chars, letters & numbers): ")
        pa_confirm = getpass.getpass("Confirm Password: ")
        if pa_pwd != pa_confirm:
            raise SystemExit("Passwords do not match.")
        pa = setup_initial_platform_admin(pa_name, pa_mobile, pa_pwd)
        print(f"One-time Platform Admin created: {pa['id']} ({mask_mobile(pa['mobile'])})")
    elif '--create-platform-admin' in sys.argv:
        idx = sys.argv.index('--create-platform-admin')
        if idx + 3 >= len(sys.argv):
            raise SystemExit("Usage: python database.py --create-platform-admin <name> <mobile> <password>")
        pa = create_platform_admin(sys.argv[idx + 1], sys.argv[idx + 2], sys.argv[idx + 3])
        print(f"Platform admin ready: {pa['id']} ({mask_mobile(pa['mobile'])})")
    info = get_db_info()
    print(f"Database ready ({info['engine']}, schema v{info['schema_version']}).")
