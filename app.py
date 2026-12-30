from functools import wraps
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import urllib.request
from flask import Flask, Response, g, jsonify, make_response, request, send_from_directory, stream_with_context
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
import database
import document_service
import geocoding_service
import integration_service
import payment_service
import sms_service

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
APP_START_TIME = time.time()

_LOG_LEVEL_NAME = os.environ.get('LOG_LEVEL', 'INFO').strip().upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL_NAME, logging.INFO),
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    stream=sys.stdout
)
logger = logging.getLogger('labourlink')

app = Flask(__name__, static_folder=None, template_folder=None)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config['SECRET_KEY'] = database.get_secret_key()
app.config['MAX_CONTENT_LENGTH'] = max(document_service.MAX_DOCUMENT_BYTES + 512 * 1024, 6 * 1024 * 1024)

SESSION_COOKIE_NAME = 'll_session'
CSRF_COOKIE_NAME = 'll_csrf'
IS_PRODUCTION = bool(os.environ.get('RENDER') or os.environ.get('FLASK_ENV', '').strip().lower() == 'production')


def _report_server_error(path: str, err: Exception):
    webhook = os.environ.get('ERROR_WEBHOOK_URL', '').strip()
    if not webhook:
        return
    clean_msg = re.sub(r'://[^@\s]+@', '://***@', str(err))[:400]
    payload = json.dumps({
        'service': 'labour-link',
        'environment': 'production' if IS_PRODUCTION else 'development',
        'path': str(path)[:120],
        'error_type': type(err).__name__,
        'message': clean_msg
    }).encode('utf-8')
    def _send():
        try:
            req = urllib.request.Request(webhook, data=payload, headers={'Content-Type': 'application/json'}, method='POST')
            urllib.request.urlopen(req, timeout=4)
        except Exception:
            pass
    threading.Thread(target=_send, daemon=True).start()


class NotificationBroker:
    """Thread-safe pub/sub broker for real-time per-account SSE notification & chat streaming."""

    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers = []  # list of (role_bucket, user_id, queue.Queue)

    def subscribe(self, role: str, user_id: str) -> tuple:
        bucket = 'admin' if role in ('employer', 'admin') else role
        q = queue.Queue(maxsize=100)
        entry = (bucket, str(user_id), q)
        with self._lock:
            self._subscribers.append(entry)
        return entry

    def unsubscribe(self, entry):
        with self._lock:
            if entry in self._subscribers:
                self._subscribers.remove(entry)

    def publish(self, notif: dict):
        if not notif:
            return
        r_type = 'admin' if notif.get('recipient_type') in ('employer', 'admin') else notif.get('recipient_type')
        r_id = str(notif.get('recipient_id') or 'all')
        with self._lock:
            subs = list(self._subscribers)
        for bucket, user_id, q in subs:
            if (r_type == 'all' or bucket == r_type) and (r_id == 'all' or user_id == r_id):
                try:
                    q.put_nowait(dict(notif))
                except queue.Full:
                    pass


class ChatBroker:
    """Thread-safe pub/sub broker for private worker <-> employer chat streams."""

    def __init__(self):
        self._lock = threading.Lock()
        self._subscribers = []  # list of (role, user_id, queue.Queue)

    def subscribe(self, role: str, user_id: str) -> tuple:
        norm_role = 'employer' if role in ('employer', 'admin') else role
        q = queue.Queue(maxsize=120)
        entry = (norm_role, str(user_id), q)
        with self._lock:
            self._subscribers.append(entry)
        return entry

    def unsubscribe(self, entry):
        with self._lock:
            if entry in self._subscribers:
                self._subscribers.remove(entry)

    def _enqueue_for(self, role: str, user_id: str, payload: dict):
        norm_role = 'employer' if role in ('employer', 'admin') else role
        uid = str(user_id)
        with self._lock:
            subs = list(self._subscribers)
        for r, sub_uid, q in subs:
            if r == norm_role and sub_uid == uid:
                try:
                    q.put_nowait(dict(payload))
                except queue.Full:
                    pass

    def publish(self, event_obj: dict):
        if not event_obj:
            return
        ev_type = event_obj.get('event')
        if ev_type == 'chat_message':
            msg = event_obj.get('message') or {}
            self._enqueue_for(msg.get('sender_type'), msg.get('sender_id'), event_obj)
            self._enqueue_for(msg.get('receiver_type'), msg.get('receiver_id'), event_obj)
            # Also mirror onto global notification stream for active portal tabs
            notif_payload = {
                '_sse_event': 'chat_message',
                'id': 0,
                'recipient_type': 'admin' if msg.get('receiver_type') in ('employer', 'admin') else msg.get('receiver_type'),
                'recipient_id': msg.get('receiver_id'),
                'message': msg,
            }
            notification_broker.publish(notif_payload)
        elif ev_type == 'chat_read':
            self._enqueue_for(event_obj.get('partner_type'), event_obj.get('partner_id'), event_obj)
            self._enqueue_for(event_obj.get('reader_type'), event_obj.get('reader_id'), event_obj)
            notif_payload = {
                '_sse_event': 'chat_read',
                'id': 0,
                'recipient_type': 'admin' if event_obj.get('partner_type') in ('employer', 'admin') else event_obj.get('partner_type'),
                'recipient_id': event_obj.get('partner_id'),
                'receipt': event_obj,
            }
            notification_broker.publish(notif_payload)


notification_broker = NotificationBroker()
chat_broker = ChatBroker()
database.register_notification_callback(notification_broker.publish)
database.register_chat_callback(chat_broker.publish)


def _get_allowed_origins() -> list:
    raw = os.environ.get('ALLOWED_ORIGINS', '').strip()
    origins = [o.strip().rstrip('/') for o in raw.split(',') if o.strip()] if raw else []
    render_url = os.environ.get('RENDER_EXTERNAL_URL', '').strip().rstrip('/')
    if render_url and render_url not in origins:
        origins.append(render_url)
    custom_dom = (os.environ.get('CUSTOM_DOMAIN') or os.environ.get('APP_DOMAIN') or '').strip().lower()
    if custom_dom:
        bare = custom_dom.removeprefix('https://').removeprefix('http://').strip('/')
        for dom in (f"https://{bare}", f"https://www.{bare}" if not bare.startswith('www.') else f"https://{bare[4:]}"):
            if dom not in origins:
                origins.append(dom)
    if not IS_PRODUCTION:
        for local in ('http://127.0.0.1:5000', 'http://localhost:5000', 'http://127.0.0.1:5500'):
            if local not in origins:
                origins.append(local)
    return origins


CORS(
    app,
    resources={r"/api/*": {"origins": _get_allowed_origins()}},
    supports_credentials=True,
    allow_headers=['Content-Type', 'Authorization', 'X-CSRF-Token'],
    methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']
)

# Initialize database schema cleanly on startup (no demo auto-seeding)
try:
    database.init_db()
    db_status = database.get_db_info()
    logger.info(
        "Labour Link DB connected: %s (persistent=%s, v%s, env=%s)",
        db_status['engine'], db_status['persistent'], db_status['schema_version'],
        'production' if IS_PRODUCTION else 'development'
    )
except Exception as startup_err:
    logger.critical("CRITICAL Database startup error: %s", startup_err)


# --- REQUEST HELPERS, AUTHENTICATION & SECURITY HEADERS ---

def _client_ip() -> str:
    fwd = request.headers.get('X-Forwarded-For', '')
    if fwd:
        return fwd.split(',')[0].strip()[:64]
    return (request.remote_addr or '127.0.0.1')[:64]


def _sanitize_str(val, max_len: int = 500) -> str:
    text = str(val or '')
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    return text.strip()[:max_len]


def _valid_mobile(mobile: str) -> bool:
    return bool(re.fullmatch(r'[6-9]\d{9}', str(mobile or '')) or (str(mobile or '').isdigit() and len(str(mobile)) == 10))


def _is_secure_transport() -> bool:
    if IS_PRODUCTION:
        return True
    proto = request.headers.get('X-Forwarded-Proto', '').lower()
    return request.is_secure or proto == 'https'


def _set_session_cookies(resp, session_info: dict, max_age: int = 43200):
    secure = _is_secure_transport()
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        session_info['token'],
        max_age=max_age,
        httponly=True,
        samesite='Lax',
        secure=secure,
        path='/'
    )
    resp.set_cookie(
        CSRF_COOKIE_NAME,
        session_info['csrf_token'],
        max_age=max_age,
        httponly=False,
        samesite='Lax',
        secure=secure,
        path='/'
    )
    return resp


def _clear_session_cookies(resp):
    resp.delete_cookie(SESSION_COOKIE_NAME, path='/')
    resp.delete_cookie(CSRF_COOKIE_NAME, path='/')
    return resp


def _extract_token():
    auth_header = request.headers.get('Authorization', '').strip()
    if auth_header.lower().startswith('bearer '):
        tok = auth_header[7:].strip()
        if tok:
            return tok, False
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, '').strip()
    if cookie_tok:
        return cookie_tok, True
    return None, False


def _current_session():
    if hasattr(g, '_cached_session'):
        return g._cached_session
    tok, from_cookie = _extract_token()
    g._session_token = tok
    g._session_from_cookie = from_cookie
    g._cached_session = database.get_session_by_token(tok) if tok else None
    return g._cached_session


def _csrf_is_valid() -> bool:
    """Enforces CSRF token check on state-changing requests authenticated via cookies or carrying CSRF cookies."""
    if request.path == '/api/webhooks/razorpay':
        return True
    sess = _current_session()
    from_cookie = getattr(g, '_session_from_cookie', False)
    header_csrf = request.headers.get('X-CSRF-Token', '').strip()
    cookie_csrf = request.cookies.get(CSRF_COOKIE_NAME, '').strip()

    if sess and from_cookie:
        return bool(header_csrf and database.hmac.compare_digest(header_csrf, sess.get('csrf_token', '')))
    if not sess and cookie_csrf:
        return bool(header_csrf and database.hmac.compare_digest(header_csrf, cookie_csrf))
    return True


@app.before_request
def security_before_request():
    g._req_started = time.monotonic()
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and request.path.startswith('/api/'):
        if not _csrf_is_valid():
            return jsonify({'error': 'CSRF validation failed. Please refresh and try again.'}), 403

        # General write rate limiting per IP
        allowed, retry = database.check_rate_limit(f"write:ip:{_client_ip()}", max_requests=120, window_seconds=60)
        if not allowed:
            resp = make_response(jsonify({'error': 'Too many requests. Please slow down.'}), 429)
            resp.headers['Retry-After'] = str(retry)
            return resp


@app.after_request
def security_after_request(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'geolocation=(self), microphone=(self), camera=(self)'
    if _is_secure_transport():
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://checkout.razorpay.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "img-src 'self' data: https://*.razorpay.com; "
        "frame-src 'self' https://api.razorpay.com https://checkout.razorpay.com; "
        "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'"
    )
    if request.path.startswith('/api/') and request.path not in ('/api/notifications/stream', '/api/messages/stream'):
        response.headers['Cache-Control'] = 'no-store'

    if request.path.startswith('/api/') and request.path not in ('/api/notifications/stream', '/api/messages/stream'):
        elapsed_ms = round((time.monotonic() - getattr(g, '_req_started', time.monotonic())) * 1000.0, 1)
        log_fn = logger.warning if response.status_code >= 500 else logger.info
        log_fn("%s %s -> %s (%.1fms)", request.method, request.path, response.status_code, elapsed_ms)
    return response


def require_auth(*allowed_roles):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            sess = _current_session()
            if not sess:
                return jsonify({'error': 'Authentication required. Please sign in.'}), 401
            if allowed_roles and sess['role'] not in allowed_roles:
                return jsonify({'error': 'You do not have permission to access this resource.'}), 403
            if sess['role'] in ('worker', 'employer', 'platform_admin') and not str(sess.get('user_id', '')).startswith(('PENDING-', 'ONBOARD-')):
                active, reason = database.is_account_active(sess['role'], sess.get('user_id'), sess.get('mobile'))
                if not active:
                    tok = getattr(g, '_session_token', None)
                    if tok:
                        database.revoke_session(tok)
                    return jsonify({'error': f"Account suspended: {reason}", 'suspended': True}), 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def _sanitize_job_for_viewer(job: dict, sess: dict = None) -> dict:
    if not job:
        return None
    clean = dict(job)
    clean.pop('admin_mobile', None)
    # Only expose internal employer/admin links & moderation details to platform_admin or the owning employer
    is_owner = sess and sess['role'] == 'employer' and sess['user_id'] in (clean.get('employer_id'), clean.get('admin_id'))
    if not (is_owner or (sess and sess['role'] == 'platform_admin')):
        clean.pop('admin_id', None)
        clean.pop('employer_id', None)
        clean.pop('moderation_reason', None)
        clean.pop('moderated_by', None)
        clean.pop('moderated_at', None)
    return clean


# --- PAGE & STATIC ROUTES ---

@app.route('/')
def index():
    candidates = [
        os.path.join(BASE_DIR, 'templates', 'index.html'),
        os.path.join(BASE_DIR, 'index.html')
    ]
    for path in candidates:
        if os.path.isfile(path):
            with open(path, 'r', encoding='utf-8') as f:
                resp = make_response(f.read(), 200)
                resp.headers['Content-Type'] = 'text/html; charset=utf-8'
                if not request.cookies.get(CSRF_COOKIE_NAME):
                    resp.set_cookie(
                        CSRF_COOKIE_NAME,
                        database.secrets.token_urlsafe(24),
                        max_age=43200,
                        httponly=False,
                        samesite='Lax',
                        secure=_is_secure_transport(),
                        path='/'
                    )
                return resp
    return "<h1>Deployment Error</h1><p>index.html not found on server.</p>", 500


@app.route('/static/<path:filename>')
def serve_static(filename):
    standard_path = os.path.join(BASE_DIR, 'static', filename)
    if os.path.isfile(standard_path):
        return send_from_directory(os.path.join(BASE_DIR, 'static'), filename)

    basename = os.path.basename(filename)
    flat_path = os.path.join(BASE_DIR, basename)
    if os.path.isfile(flat_path):
        return send_from_directory(BASE_DIR, basename)

    nested_path = os.path.join(BASE_DIR, 'static', basename)
    if os.path.isfile(nested_path):
        return send_from_directory(os.path.join(BASE_DIR, 'static'), basename)

    return f"Static asset {filename} not found", 404


# --- HEALTH & PUBLIC AGGREGATE STATS ---

@app.route('/api/health', methods=['GET'])
def health_check():
    db_info = database.get_db_info()
    stats = database.get_dashboard_stats() if db_info.get('connected') else {}
    notif_status = sms_service.get_notification_provider_status()
    geo_status = geocoding_service.get_geocoding_provider_status()
    pay_status = payment_service.get_payment_gateway_status()
    geo_external = any(
        bool(geo_status.get(k))
        for k in ('google_maps', 'opencage', 'locationiq', 'nominatim')
    )
    return jsonify({
        'status': 'ok' if db_info.get('connected') else 'degraded',
        'environment': 'production' if IS_PRODUCTION else 'development',
        'uptime_seconds': round(time.time() - APP_START_TIME, 1),
        'database': db_info,
        'providers': {
            'sms_otp_configured': bool(notif_status.get('sms_configured')),
            'email_configured': bool(notif_status.get('email_configured')),
            'sms_alerts_enabled': bool(notif_status.get('sms_configured') and notif_status.get('sms_approved')),
            'whatsapp_configured': bool(notif_status.get('whatsapp_configured')),
            'whatsapp_alerts_enabled': bool(notif_status.get('whatsapp_configured') and notif_status.get('whatsapp_approved')),
            'geocoding_external': geo_external,
            'geocoding_fallback_ready': bool(geo_status.get('gazetteer_fallback', True)),
            'payment_gateway_configured': bool(pay_status.get('configured') and pay_status.get('mode') != 'live_blocked'),
            'payment_gateway_mode': pay_status.get('mode'),
            'payment_allow_live': bool(os.environ.get('PAYMENT_ALLOW_LIVE', 'false').strip().lower() == 'true'),
        },
        'integrations': integration_service.get_public_integration_summary(),
        'stats': stats
    }), 200 if db_info.get('connected') else 500


@app.route('/api/readyz', methods=['GET'])
def readiness_check():
    db_info = database.get_db_info()
    ready = bool(db_info.get('connected') and db_info.get('schema_version', 0) >= 11)
    return jsonify({'ready': ready, 'engine': db_info.get('engine'), 'schema_version': db_info.get('schema_version')}), 200 if ready else 503


@app.route('/api/stats', methods=['GET'])
def get_stats():
    sess = _current_session()
    scope = request.args.get('scope', '').strip()
    emp_id = sess['user_id'] if (scope == 'employer' and sess and sess['role'] == 'employer') else None
    stats = database.get_dashboard_stats(employer_id=emp_id)
    return jsonify(stats)


# --- SESSION, CSRF & OTP AUTHENTICATION ROUTES ---

@app.route('/api/auth/csrf-token', methods=['GET'])
def get_csrf_token():
    sess = _current_session()
    token = sess['csrf_token'] if sess else (request.cookies.get(CSRF_COOKIE_NAME) or database.secrets.token_urlsafe(24))
    resp = jsonify({'csrf_token': token})
    if not sess and not request.cookies.get(CSRF_COOKIE_NAME):
        resp.set_cookie(
            CSRF_COOKIE_NAME,
            token,
            max_age=43200,
            httponly=False,
            samesite='Lax',
            secure=_is_secure_transport(),
            path='/'
        )
    return resp


@app.route('/api/auth/session', methods=['GET'])
def get_current_session_endpoint():
    sess = _current_session()
    if not sess:
        csrf_tok = request.cookies.get(CSRF_COOKIE_NAME) or database.secrets.token_urlsafe(24)
        resp = jsonify({'authenticated': False, 'role': None, 'user': None, 'csrf_token': csrf_tok})
        if not request.cookies.get(CSRF_COOKIE_NAME):
            resp.set_cookie(
                CSRF_COOKIE_NAME, csrf_tok, max_age=43200,
                httponly=False, samesite='Lax', secure=_is_secure_transport(), path='/'
            )
        return resp

    user_data = None
    if sess['role'] == 'worker':
        w = database.get_worker_by_id(sess['user_id']) or (database.get_worker_by_mobile(sess['mobile']) if sess.get('mobile') else None)
        user_data = database.redact_worker_for_viewer(w, 'worker', is_owner=True) if w else {
            'id': None, 'mobile': sess.get('mobile'), 'phone_verified': True
        }
    elif sess['role'] in ('employer', 'employer_onboarding'):
        emp = database.get_employer_by_mobile(sess.get('mobile')) or database.get_admin_by_mobile(sess.get('mobile'))
        user_data = database.sanitize_account(emp) if emp else {'mobile': sess.get('mobile'), 'phone_verified': True}
    elif sess['role'] == 'platform_admin':
        pa = database.get_platform_admin_by_id(sess['user_id'])
        user_data = database.sanitize_account(pa)

    return jsonify({
        'authenticated': True,
        'role': sess['role'],
        'user_id': sess['user_id'],
        'mobile': sess.get('mobile'),
        'csrf_token': sess['csrf_token'],
        'expires_at': sess['expires_at'],
        'user': user_data
    })


@app.route('/api/auth/logout', methods=['POST'])
def logout_endpoint():
    _current_session()
    tok = getattr(g, '_session_token', None)
    if tok:
        database.revoke_session(tok)
    resp = make_response(jsonify({'success': True, 'message': 'Logged out successfully'}))
    return _clear_session_cookies(resp)


@app.route('/api/auth/send-otp', methods=['POST'])
def send_otp():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    if not _valid_mobile(mobile):
        return jsonify({'error': 'Please enter a valid 10-digit mobile number'}), 400

    purpose = _sanitize_str(data.get('purpose') or 'auth', 40)
    if purpose not in ('auth', 'employer_signup', 'password_reset'):
        return jsonify({'error': 'Invalid OTP purpose'}), 400

    ip = _client_ip()
    ok_mob, retry_mob = database.check_rate_limit(f"send_otp:mob:{mobile}", max_requests=3, window_seconds=300, lockout_seconds=300)
    if not ok_mob:
        resp = make_response(jsonify({'error': f'Too many OTP requests for this mobile. Try again in {retry_mob}s.'}), 429)
        resp.headers['Retry-After'] = str(retry_mob)
        return resp

    ok_ip, retry_ip = database.check_rate_limit(f"send_otp:ip:{ip}", max_requests=12, window_seconds=300, lockout_seconds=300)
    if not ok_ip:
        resp = make_response(jsonify({'error': 'Too many OTP requests from this network. Please wait before trying again.'}), 429)
        resp.headers['Retry-After'] = str(retry_ip)
        return resp

    email = _sanitize_str(data.get('email', ''), 120) or None
    otp = database.generate_secure_otp()
    sms_result = sms_service.send_real_otp(mobile, otp, email=email)
    if IS_PRODUCTION and not sms_result.get('delivered'):
        return jsonify({
            'error': sms_result.get('error') or 'SMS OTP delivery provider failed. Check server provider configuration.',
            'real_sms_sent': False,
            'provider': sms_result.get('provider', 'none')
        }), 503

    database.save_otp(mobile, otp, purpose=purpose)

    delivered = bool(sms_result.get('delivered', False))
    return jsonify({
        'success': True,
        'mobile': mobile,
        'purpose': purpose,
        'real_sms_sent': delivered,
        'provider': sms_result.get('provider', 'none'),
        'sms_status': sms_result.get('message') or sms_result.get('error'),
        'expires_in_seconds': database.OTP_EXPIRY_SECONDS,
        'message': (
            f"Verification code sent to +91 {mobile}"
            if delivered
            else f"Verification code generated locally for +91 {mobile} (SMS provider not configured)."
        )
    })


@app.route('/api/auth/verify-otp', methods=['POST'])
def verify_otp_endpoint():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    otp = _sanitize_str(data.get('otp', ''), 10)
    requested_role = _sanitize_str(data.get('role') or 'worker', 30)
    purpose = _sanitize_str(data.get('purpose') or 'auth', 40)

    if not _valid_mobile(mobile):
        return jsonify({'error': 'Valid 10-digit mobile number is required'}), 400

    ok_rate, retry = database.check_rate_limit(f"verify_otp:ip:{_client_ip()}", max_requests=20, window_seconds=300, lockout_seconds=300)
    if not ok_rate:
        resp = make_response(jsonify({'error': 'Too many verification attempts. Try again later.'}), 429)
        resp.headers['Retry-After'] = str(retry)
        return resp

    result = database.verify_otp_detailed(mobile, otp, purpose=purpose, consume=True)
    if not result['valid']:
        reason = result['reason']
        if reason in ('max_attempts', 'locked'):
            return jsonify({'error': 'Maximum OTP attempts exceeded. Please request a new OTP later.'}), 429
        if reason == 'expired':
            return jsonify({'error': 'OTP has expired. Please request a new code.'}), 400
        return jsonify({'error': 'Invalid or expired OTP. Please check and try again.'}), 400

    database.reset_rate_limit(f"verify_otp:ip:{_client_ip()}")
    ip = _client_ip()
    ua = request.headers.get('User-Agent', '')

    if requested_role in ('employer', 'admin'):
        employer = database.get_employer_by_mobile(mobile) or database.get_admin_by_mobile(mobile)
        if employer and purpose == 'auth':
            if employer.get('is_active') is not None and int(employer.get('is_active')) == 0:
                reason = employer.get('suspended_reason') or 'Suspended by Platform Administrator.'
                return jsonify({'error': f"Account suspended: {reason}", 'suspended': True}), 403
            database.mark_phone_verified('employer', mobile)
            emp_fresh = database.sanitize_account(database.get_employer_by_mobile(mobile) or database.get_admin_by_mobile(mobile))
            sess = database.create_session('employer', emp_fresh['id'], mobile=mobile, ip_address=ip, user_agent=ua)
            resp = make_response(jsonify({
                'success': True,
                'mobile': mobile,
                'role': 'employer',
                'is_registered_admin': True,
                'admin': emp_fresh,
                'token': sess['token'],
                'csrf_token': sess['csrf_token'],
                'expires_at': sess['expires_at']
            }))
            return _set_session_cookies(resp, sess)

        # Unregistered employer phone verification for signup
        sess = database.create_session('employer_onboarding', f"ONBOARD-{mobile}", mobile=mobile, ip_address=ip, user_agent=ua, ttl_hours=1)
        resp = make_response(jsonify({
            'success': True,
            'mobile': mobile,
            'role': 'employer_onboarding',
            'is_registered_admin': False,
            'admin': None,
            'token': sess['token'],
            'csrf_token': sess['csrf_token'],
            'expires_at': sess['expires_at']
        }))
        return _set_session_cookies(resp, sess, max_age=3600)

    # Default: worker phone verification
    worker = database.get_worker_by_mobile(mobile)
    if worker and worker.get('is_active') is not None and int(worker.get('is_active')) == 0:
        reason = worker.get('suspended_reason') or 'Suspended by Platform Administrator.'
        return jsonify({'error': f"Account suspended: {reason}", 'suspended': True}), 403
    database.mark_phone_verified('worker', mobile)
    worker = database.get_worker_by_mobile(mobile)
    worker_uid = worker['id'] if worker else f"PENDING-{mobile}"
    sess = database.create_session('worker', worker_uid, mobile=mobile, ip_address=ip, user_agent=ua)
    sanitized_worker = database.redact_worker_for_viewer(worker, 'worker', is_owner=True) if worker else None

    resp = make_response(jsonify({
        'success': True,
        'mobile': mobile,
        'role': 'worker',
        'is_registered_worker': bool(worker),
        'worker': sanitized_worker,
        'token': sess['token'],
        'csrf_token': sess['csrf_token'],
        'expires_at': sess['expires_at']
    }))
    return _set_session_cookies(resp, sess)


# --- EMPLOYER REGISTRATION, PASSWORD LOGIN & PASSWORD RESET ---

@app.route('/api/auth/admin/register', methods=['POST'])
@app.route('/api/auth/employer/register', methods=['POST'])
def admin_register():
    data = request.get_json() or {}
    name = _sanitize_str(data.get('name', ''), 100)
    mobile = database.normalize_mobile(data.get('mobile', ''))
    password = str(data.get('password', '')).strip()
    company = _sanitize_str(data.get('company', ''), 120)
    gst = _sanitize_str(data.get('gst', ''), 40)
    region = _sanitize_str(data.get('region', ''), 80)
    inline_otp = _sanitize_str(data.get('otp', ''), 10)

    if not name or not _valid_mobile(mobile) or not password:
        return jsonify({'error': 'Full name, valid 10-digit mobile number, and strong password are required'}), 400

    pwd_ok, pwd_err = database.validate_password_strength(password)
    if not pwd_ok:
        return jsonify({'error': pwd_err}), 400

    # Require verified mobile ownership via OTP session OR inline OTP verification first (prevents account enumeration)
    sess = _current_session()
    phone_verified = bool(
        sess and sess['role'] in ('employer_onboarding', 'employer', 'platform_admin')
        and (sess['role'] == 'platform_admin' or sess.get('mobile') == mobile)
    )
    if not phone_verified and inline_otp:
        phone_verified = database.verify_otp(mobile, inline_otp, purpose='employer_signup', consume=True) or \
                         database.verify_otp(mobile, inline_otp, purpose='auth', consume=True)
    if not phone_verified:
        return jsonify({'error': 'Mobile number must be verified via OTP before creating an employer account.'}), 403

    # Prevent account takeover: reject registration if mobile already belongs to an employer
    if database.get_employer_by_mobile(mobile) or database.get_admin_by_mobile(mobile):
        return jsonify({'error': 'An employer account already exists for this mobile number. Please sign in.'}), 409

    employer = database.create_employer(name, mobile, password, company, gst, region, phone_verified=True)
    clean_emp = database.sanitize_account(employer)

    if sess and getattr(g, '_session_token', None) and sess['role'] == 'employer_onboarding':
        database.revoke_session(g._session_token)

    new_sess = database.create_session('employer', clean_emp['id'], mobile=mobile, ip_address=_client_ip(), user_agent=request.headers.get('User-Agent', ''))
    resp = make_response(jsonify({
        'success': True,
        'admin': clean_emp,
        'employer': clean_emp,
        'token': new_sess['token'],
        'csrf_token': new_sess['csrf_token'],
        'expires_at': new_sess['expires_at']
    }))
    return _set_session_cookies(resp, new_sess)


@app.route('/api/auth/admin/login', methods=['POST'])
@app.route('/api/auth/employer/login', methods=['POST'])
def admin_login():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    password = str(data.get('password', '') or '').strip()
    otp = _sanitize_str(data.get('otp', ''), 10)

    if not _valid_mobile(mobile):
        return jsonify({'error': 'Please enter a valid 10-digit mobile number'}), 400

    ok_ip, retry = database.check_rate_limit(f"emp_login:ip:{_client_ip()}", max_requests=15, window_seconds=300, lockout_seconds=300)
    if not ok_ip:
        resp = make_response(jsonify({'error': f'Too many login attempts. Try again in {retry}s.'}), 429)
        resp.headers['Retry-After'] = str(retry)
        return resp

    if password:
        auth_res = database.authenticate_employer(mobile, password)
        if not auth_res['success']:
            return jsonify({'error': auth_res['error'], 'suspended': bool(auth_res.get('suspended'))}), auth_res['status_code']
        clean_emp = auth_res['user']
    elif otp:
        emp = database.get_employer_by_mobile(mobile) or database.get_admin_by_mobile(mobile)
        if not emp:
            return jsonify({'error': 'Invalid mobile number or OTP'}), 401
        if emp.get('is_active') is not None and int(emp.get('is_active')) == 0:
            reason = emp.get('suspended_reason') or 'Suspended by Platform Administrator.'
            return jsonify({'error': f"Account suspended: {reason}", 'suspended': True}), 403
        if not database.verify_otp(mobile, otp, purpose='auth', consume=True):
            return jsonify({'error': 'Invalid or expired OTP'}), 400
        database.mark_phone_verified('employer', mobile)
        clean_emp = database.sanitize_account(database.get_employer_by_mobile(mobile) or database.get_admin_by_mobile(mobile))
    else:
        return jsonify({'error': 'Password or OTP is required to sign in'}), 400

    database.reset_rate_limit(f"emp_login:ip:{_client_ip()}")
    sess = database.create_session('employer', clean_emp['id'], mobile=mobile, ip_address=_client_ip(), user_agent=request.headers.get('User-Agent', ''))
    resp = make_response(jsonify({
        'success': True,
        'admin': clean_emp,
        'employer': clean_emp,
        'token': sess['token'],
        'csrf_token': sess['csrf_token'],
        'expires_at': sess['expires_at']
    }))
    return _set_session_cookies(resp, sess)


@app.route('/api/auth/forgot-password/request', methods=['POST'])
def forgot_password_request():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    role = _sanitize_str(data.get('role') or 'employer', 30)
    if not _valid_mobile(mobile):
        return jsonify({'error': 'Please enter a valid 10-digit mobile number'}), 400
    if role not in ('employer', 'admin', 'platform_admin'):
        return jsonify({'error': 'Invalid account role'}), 400

    ok_mob, retry = database.check_rate_limit(f"pwd_reset:mob:{mobile}", max_requests=3, window_seconds=300, lockout_seconds=300)
    if not ok_mob:
        resp = make_response(jsonify({'error': f'Too many reset requests. Try again in {retry}s.'}), 429)
        resp.headers['Retry-After'] = str(retry)
        return resp

    notif_cfg = sms_service.get_notification_provider_status()
    if IS_PRODUCTION and not notif_cfg.get('sms_configured'):
        return jsonify({
            'error': 'SMS OTP delivery service is not configured yet on this server. Password reset via OTP is temporarily unavailable.',
            'real_sms_sent': False,
            'service_unavailable': True
        }), 503

    exists = (
        database.get_platform_admin_by_mobile(mobile)
        if role == 'platform_admin'
        else (database.get_employer_by_mobile(mobile) or database.get_admin_by_mobile(mobile))
    )
    if exists:
        otp = database.generate_secure_otp()
        sms_res = sms_service.send_real_otp(mobile, otp, email=exists.get('email'))
        if not IS_PRODUCTION or sms_res.get('delivered'):
            database.save_otp(mobile, otp, purpose='password_reset')

    if not notif_cfg.get('sms_configured'):
        return jsonify({
            'success': True,
            'real_sms_sent': False,
            'message': f"SMS delivery is not configured on this server. Local development reset OTP prepared if +91 {mobile} is registered."
        })

    # Generic response prevents user enumeration
    return jsonify({
        'success': True,
        'real_sms_sent': True,
        'message': f"If an account exists for +91 {mobile}, a password reset OTP has been sent."
    })


@app.route('/api/auth/forgot-password/reset', methods=['POST'])
def forgot_password_reset():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    otp = _sanitize_str(data.get('otp', ''), 10)
    new_password = str(data.get('new_password', '') or '').strip()
    role = _sanitize_str(data.get('role') or 'employer', 30)

    if not _valid_mobile(mobile) or not otp or not new_password:
        return jsonify({'error': 'Mobile number, OTP, and new password are required'}), 400

    pwd_ok, pwd_err = database.validate_password_strength(new_password)
    if not pwd_ok:
        return jsonify({'error': pwd_err}), 400

    ok_rate, retry = database.check_rate_limit(f"pwd_reset_verify:ip:{_client_ip()}", max_requests=10, window_seconds=300, lockout_seconds=300)
    if not ok_rate:
        resp = make_response(jsonify({'error': 'Too many attempts. Try again later.'}), 429)
        resp.headers['Retry-After'] = str(retry)
        return resp

    otp_res = database.verify_otp_detailed(mobile, otp, purpose='password_reset', consume=True)
    if not otp_res['valid']:
        status_code = 429 if otp_res['reason'] in ('max_attempts', 'locked') else 400
        return jsonify({'error': 'Invalid, expired, or locked OTP code.'}), status_code

    if not database.reset_account_password(role, mobile, new_password):
        return jsonify({'error': 'Account not found for password reset.'}), 404

    return jsonify({'success': True, 'message': 'Password reset successfully. Please sign in with your new password.'})


# --- PLATFORM ADMINISTRATOR AUTH & OVERSIGHT ---

@app.route('/api/platform-admin/setup', methods=['GET', 'POST'])
def platform_admin_one_time_setup():
    setup_required = (database.count_platform_admins() == 0)
    expected_tok = os.environ.get('ADMIN_SETUP_TOKEN', '').strip()
    token_configured = len(expected_tok) >= 16

    if request.method == 'GET':
        return jsonify({
            'setup_required': setup_required,
            'web_setup_enabled': bool(setup_required and token_configured)
        })

    if not setup_required:
        return jsonify({'error': 'Platform administrator already initialized. One-time setup is closed.'}), 403
    if not token_configured:
        return jsonify({'error': 'One-time web setup is disabled. Set ADMIN_SETUP_TOKEN (16+ chars) or run CLI setup.'}), 403

    ok_ip, retry = database.check_rate_limit(f"pa_setup:ip:{_client_ip()}", max_requests=5, window_seconds=900, lockout_seconds=900)
    if not ok_ip:
        resp = make_response(jsonify({'error': f'Too many setup attempts. Try again in {retry}s.'}), 429)
        resp.headers['Retry-After'] = str(retry)
        return resp

    data = request.get_json(silent=True) or {}
    provided_tok = (request.headers.get('X-Admin-Setup-Token') or data.get('setup_token') or '').strip()
    if not provided_tok or not database.hmac.compare_digest(provided_tok, expected_tok):
        return jsonify({'error': 'Invalid one-time setup token.'}), 403

    name = _sanitize_str(data.get('name', ''), 100)
    mobile = database.normalize_mobile(data.get('mobile', ''))
    password = str(data.get('password', '') or '').strip()
    email = _sanitize_str(data.get('email', ''), 120) or None

    if not name or not _valid_mobile(mobile) or not password:
        return jsonify({'error': 'Full name, valid 10-digit mobile number, and strong password are required.'}), 400

    try:
        pa = database.setup_initial_platform_admin(name, mobile, password, email=email, ip_address=_client_ip())
        database.reset_rate_limit(f"pa_setup:ip:{_client_ip()}")
        return jsonify({
            'success': True,
            'platform_admin': pa,
            'message': 'Initial Platform Administrator created. One-time setup is now locked.'
        }), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/platform-admin/login', methods=['POST'])
def platform_admin_login():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    password = str(data.get('password', '') or '').strip()

    if not _valid_mobile(mobile) or not password:
        return jsonify({'error': 'Mobile number and password are required'}), 400

    ok_ip, retry = database.check_rate_limit(f"pa_login:ip:{_client_ip()}", max_requests=10, window_seconds=300, lockout_seconds=900)
    if not ok_ip:
        resp = make_response(jsonify({'error': f'Too many login attempts. Try again in {retry}s.'}), 429)
        resp.headers['Retry-After'] = str(retry)
        return resp

    auth_res = database.authenticate_platform_admin(mobile, password)
    if not auth_res['success']:
        return jsonify({'error': auth_res['error']}), auth_res['status_code']

    database.reset_rate_limit(f"pa_login:ip:{_client_ip()}")
    pa_clean = auth_res['user']
    sess = database.create_session('platform_admin', pa_clean['id'], mobile=mobile, ip_address=_client_ip(), user_agent=request.headers.get('User-Agent', ''))
    resp = make_response(jsonify({
        'success': True,
        'platform_admin': pa_clean,
        'token': sess['token'],
        'csrf_token': sess['csrf_token'],
        'expires_at': sess['expires_at']
    }))
    return _set_session_cookies(resp, sess, max_age=14400)


@app.route('/api/platform-admin/overview', methods=['GET'])
@require_auth('platform_admin')
def platform_admin_overview():
    workers = [database.redact_worker_for_viewer(w, 'platform_admin') for w in database.get_workers()]
    employers = database.get_employers()
    jobs = [_sanitize_job_for_viewer(j, _current_session()) for j in database.get_jobs(include_moderated=True)]
    complaints = database.get_complaints()
    verifications = database.get_verification_documents()
    reviews = database.get_reviews(include_hidden=True)
    suspicious_activity = database.get_suspicious_activity_summary()
    audit_logs = database.get_audit_logs(limit=100)
    stats = database.get_dashboard_stats()
    return jsonify({
        'stats': stats,
        'workers': workers,
        'employers': employers,
        'jobs': jobs,
        'complaints': complaints,
        'verifications': verifications,
        'reviews': reviews,
        'suspicious_activity': suspicious_activity,
        'audit_logs': audit_logs,
        'integrations': integration_service.get_all_integrations_status(),
    })


@app.route('/api/platform-admin/integrations', methods=['GET'])
@require_auth('platform_admin')
def platform_admin_integrations_status():
    return jsonify({
        'integrations': integration_service.get_all_integrations_status()
    })


@app.route('/api/platform-admin/integrations/test', methods=['POST'])
@require_auth('platform_admin')
def platform_admin_integrations_test():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    target = _sanitize_str(data.get('integration') or 'all', 40) or 'all'
    try:
        if target == 'all':
            results = integration_service.test_all_integrations()
        else:
            tested_item = integration_service.test_integration(target)
            results = integration_service.get_all_integrations_status()
            target = tested_item['id']
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400

    summary_map = {item['id']: item['status'] for item in results}
    database.record_audit_log(
        sess['role'], sess['user_id'], 'integration_test',
        'system', target,
        details={'results': summary_map},
        ip_address=_client_ip()
    )
    return jsonify({
        'success': True,
        'tested': target,
        'integrations': results,
    })


@app.route('/api/platform-admin/backup', methods=['POST'])
@require_auth('platform_admin')
def platform_admin_backup_endpoint():
    sess = _current_session()
    res = database.export_backup()
    backup_name = os.path.basename(res.get('filepath') or '')
    database.record_audit_log(
        sess['role'], sess['user_id'], 'database_backup',
        'system', backup_name or 'backup',
        details={'counts': res.get('counts', {})},
        ip_address=_client_ip()
    )
    return jsonify({
        'success': bool(res.get('success')),
        'backup_file': backup_name,
        'counts': res.get('counts', {}),
        'sqlite_snapshot': bool(res.get('sqlite_snapshot'))
    })


@app.route('/api/admin/accounts', methods=['GET'])
@require_auth('platform_admin')
def admin_list_accounts_endpoint():
    role_filter = _sanitize_str(request.args.get('role', ''), 30).lower()
    status_filter = _sanitize_str(request.args.get('status', ''), 30).lower()
    q = _sanitize_str(request.args.get('q', ''), 100) or None

    workers = [database.redact_worker_for_viewer(w, 'platform_admin') for w in database.get_workers(query=q)] if role_filter in ('', 'all', 'worker') else []
    employers = database.get_employers(query=q) if role_filter in ('', 'all', 'employer') else []
    if status_filter == 'suspended':
        workers = [w for w in workers if int(w.get('is_active') if w.get('is_active') is not None else 1) == 0]
        employers = [e for e in employers if int(e.get('is_active') if e.get('is_active') is not None else 1) == 0]
    elif status_filter == 'active':
        workers = [w for w in workers if int(w.get('is_active') if w.get('is_active') is not None else 1) == 1]
        employers = [e for e in employers if int(e.get('is_active') if e.get('is_active') is not None else 1) == 1]

    return jsonify({'workers': workers, 'employers': employers})


@app.route('/api/admin/accounts/<target_type>/<target_id>', methods=['PATCH', 'POST'])
@require_auth('platform_admin')
def admin_moderate_account_endpoint(target_type, target_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    action = _sanitize_str(data.get('action', ''), 20)
    reason = _sanitize_str(data.get('reason', ''), 400)
    if not action:
        return jsonify({'error': "action ('suspend' or 'restore') is required"}), 400
    try:
        updated = database.moderate_account(
            target_type, target_id, action,
            sess['role'], sess['user_id'], reason=reason, ip_address=_client_ip()
        )
        return jsonify({'success': True, 'account': updated}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/admin/jobs/<job_id>/moderate', methods=['PATCH', 'POST'])
@require_auth('platform_admin')
def admin_moderate_job_endpoint(job_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    action = _sanitize_str(data.get('action', ''), 20)
    reason = _sanitize_str(data.get('reason', ''), 400)
    if not action:
        return jsonify({'error': "action ('suspend' or 'restore') is required"}), 400
    try:
        updated = database.moderate_job(
            job_id, action, sess['role'], sess['user_id'],
            reason=reason, ip_address=_client_ip()
        )
        return jsonify({'success': True, 'job': _sanitize_job_for_viewer(updated, sess)}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/admin/suspicious', methods=['GET'])
@require_auth('platform_admin')
def admin_suspicious_activity_endpoint():
    return jsonify(database.get_suspicious_activity_summary())


@app.route('/api/admin/audit-logs', methods=['GET'])
@require_auth('platform_admin')
def admin_audit_logs_endpoint():
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        limit = 100
    action = _sanitize_str(request.args.get('action', ''), 60) or None
    target_type = _sanitize_str(request.args.get('target_type', ''), 60) or None
    return jsonify(database.get_audit_logs(limit=limit, action=action, target_type=target_type))


# --- GEOLOCATION & PROVIDER STATUS ROUTES ---

@app.route('/api/location/providers', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def location_providers_status():
    pay_status = payment_service.get_payment_gateway_status()
    return jsonify({
        'geocoding': geocoding_service.get_geocoding_provider_status(),
        'notifications': sms_service.get_notification_provider_status(),
        'payment': {
            'configured': bool(pay_status.get('configured') and pay_status.get('mode') != 'live_blocked'),
            'mode': pay_status.get('mode'),
            'error': pay_status.get('error'),
        },
    })


@app.route('/api/location/geocode', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def geocode_address_endpoint():
    data = request.get_json() or {}
    addr = _sanitize_str(data.get('address', ''), 240)
    pin = _sanitize_str(data.get('pincode', ''), 12)
    dist = _sanitize_str(data.get('district', ''), 100)
    landmark = _sanitize_str(data.get('landmark', ''), 120)
    if not any([addr, pin, dist, landmark]):
        return jsonify({'error': 'Provide address, pincode, district, or landmark to geocode.'}), 400
    res = geocoding_service.geocode_location(address=addr, pincode=pin, district=dist, landmark=landmark)
    return jsonify(res)


def _parse_float_arg(raw):
    if raw is None or str(raw).strip() == '':
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# --- EMPLOYER PROFILE & BROADCAST ROUTES ---

@app.route('/api/admin/profile', methods=['PUT'])
@require_auth('employer', 'platform_admin')
def update_admin_profile_endpoint():
    sess = _current_session()
    data = request.get_json() or {}
    target_mobile = sess['mobile'] if sess['role'] == 'employer' else database.normalize_mobile(data.get('mobile', ''))
    if not _valid_mobile(target_mobile):
        return jsonify({'error': 'Valid employer mobile number is required'}), 400

    safe_payload = {
        'name': _sanitize_str(data.get('name', ''), 100) if data.get('name') is not None else None,
        'company': _sanitize_str(data.get('company', ''), 120) if data.get('company') is not None else None,
        'gst': _sanitize_str(data.get('gst', ''), 40) if data.get('gst') is not None else None,
        'region': _sanitize_str(data.get('region', ''), 80) if data.get('region') is not None else None,
    }
    if 'sms_notifications_consent' in data:
        safe_payload['sms_notifications_consent'] = bool(data.get('sms_notifications_consent'))
    if 'whatsapp_notifications_consent' in data:
        safe_payload['whatsapp_notifications_consent'] = bool(data.get('whatsapp_notifications_consent'))
    safe_payload = {k: v for k, v in safe_payload.items() if v is not None}

    updated = database.update_admin_profile(target_mobile, safe_payload)
    if not updated:
        return jsonify({'error': 'Employer account not found'}), 404

    clean_emp = database.sanitize_account(updated)
    return jsonify({'success': True, 'admin': clean_emp, 'employer': clean_emp})


@app.route('/api/admin/broadcast', methods=['POST'])
@require_auth('employer', 'platform_admin')
def admin_broadcast():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    title = _sanitize_str(data.get('title', 'Site Shift Reminder'), 120) or 'Site Shift Reminder'
    message = _sanitize_str(data.get('message', 'Please report to the work site 15 minutes before shift start.'), 500)
    emp_id = sess['user_id'] if sess['role'] == 'employer' else None
    accepted_apps = database.get_employer_applications(emp_id, status='Accepted')
    seen_workers = {}
    for row in accepted_apps:
        wid = row.get('worker_id')
        if wid and wid not in seen_workers:
            seen_workers[wid] = row
    if not seen_workers:
        return jsonify({
            'success': True,
            'recipients_count': 0,
            'sms_sent': 0,
            'message': 'No accepted workers on your roster to notify yet.'
        })
    sms_sent = 0
    for wid, row in seen_workers.items():
        database.create_notification('worker', wid, title, message, notif_type='shift_alert', job_id=row.get('job_id'))
        worker_rec = database.get_worker_by_id(wid)
        if worker_rec and worker_rec.get('sms_notifications_consent'):
            res = sms_service.send_real_sms_message(worker_rec.get('mobile'), f"{title}: {message}", user_consented=True)
            if res.get('delivered'):
                sms_sent += 1
    return jsonify({
        'success': True,
        'recipients_count': len(seen_workers),
        'sms_sent': sms_sent,
        'message': f"Sent real-time shift alert to {len(seen_workers)} accepted worker(s) ({sms_sent} consented SMS)."
    })


# --- WORKERS (USER PORTAL) ROUTES ---

@app.route('/api/workers', methods=['GET'])
@require_auth('employer', 'platform_admin')
def list_workers():
    sess = _current_session()
    query = _sanitize_str(request.args.get('q', ''), 80)
    trade = _sanitize_str(request.args.get('trade', ''), 80)
    status = _sanitize_str(request.args.get('status', ''), 40)
    job_id = _sanitize_str(request.args.get('job_id', ''), 40)
    ref_lat = _parse_float_arg(request.args.get('lat'))
    ref_lng = _parse_float_arg(request.args.get('lng'))
    radius_km = _parse_float_arg(request.args.get('radius_km'))

    if job_id:
        job = database.get_job_by_id(job_id)
        if job and (sess['role'] == 'platform_admin' or sess['user_id'] in (job.get('employer_id'), job.get('admin_id'))):
            if ref_lat is None and ref_lng is None and geocoding_service.is_valid_coordinates(job.get('latitude'), job.get('longitude')):
                ref_lat, ref_lng = job.get('latitude'), job.get('longitude')
                if radius_km is None and job.get('radius_km'):
                    radius_km = float(job['radius_km'])

    workers = database.get_workers(
        query=query or None, trade=trade or None, status=status or None,
        ref_lat=ref_lat, ref_lng=ref_lng, radius_km=radius_km
    )

    if sess['role'] == 'platform_admin':
        return jsonify([database.redact_worker_for_viewer(w, 'platform_admin') for w in workers])

    linked_ids = database.get_employer_linked_worker_ids(sess['user_id'])
    return jsonify([
        database.redact_worker_for_viewer(w, 'employer', is_linked_to_viewer=(w['id'] in linked_ids))
        for w in workers
    ])


@app.route('/api/workers/<worker_id>', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def get_worker(worker_id):
    sess = _current_session()
    match = database.get_worker_by_id(worker_id)
    if not match:
        return jsonify({'error': 'Worker not found'}), 404

    if sess['role'] == 'platform_admin':
        return jsonify(database.redact_worker_for_viewer(match, 'platform_admin'))
    if sess['role'] == 'worker':
        if sess['user_id'] != worker_id:
            return jsonify({'error': 'You can only view your own worker profile.'}), 403
        return jsonify(database.redact_worker_for_viewer(match, 'worker', is_owner=True))

    linked_ids = database.get_employer_linked_worker_ids(sess['user_id'])
    if worker_id not in linked_ids:
        return jsonify({'error': 'You can only view detailed profiles for workers linked to your jobs.'}), 403
    return jsonify(database.redact_worker_for_viewer(match, 'employer', is_linked_to_viewer=True))


@app.route('/api/workers', methods=['POST'])
@require_auth('worker', 'platform_admin')
def register_worker():
    sess = _current_session()
    data = request.get_json() or {}
    name = _sanitize_str(data.get('name', ''), 100)
    mobile = database.normalize_mobile(data.get('mobile', ''))

    if not name or not _valid_mobile(mobile):
        return jsonify({'error': 'Full name and valid 10-digit mobile number are required'}), 400

    # Workers can only register/update their own verified phone number
    if sess['role'] == 'worker' and sess.get('mobile') != mobile:
        return jsonify({'error': 'You can only register a profile for your own verified mobile number.'}), 403

    if (data.get('latitude') is not None or data.get('longitude') is not None) and not geocoding_service.is_valid_coordinates(data.get('latitude'), data.get('longitude')):
        return jsonify({'error': 'Invalid latitude/longitude coordinates.'}), 400

    safe_data = dict(data)
    safe_data['name'] = name
    safe_data['mobile'] = mobile
    safe_data['phone_verified'] = True
    # Only keep non-administrative fields
    safe_data['status'] = 'Registered' if data.get('status') not in ('Registered', 'Confirmed') else data.get('status')
    if sess['role'] == 'worker':
        # Self-registration defaults to 'Registered' (or preserves existing Confirmed status safely)
        existing = database.get_worker_by_mobile(mobile)
        safe_data['status'] = existing['status'] if existing else 'Registered'

    saved_worker = database.create_worker(safe_data)
    if sess['role'] == 'worker' and getattr(g, '_session_token', None):
        database.update_session_user_id(g._session_token, saved_worker['id'])

    return jsonify({
        'success': True,
        'message': 'Worker registered successfully!',
        'worker': database.redact_worker_for_viewer(saved_worker, 'worker', is_owner=True)
    }), 201


@app.route('/api/workers/<worker_id>', methods=['PUT', 'PATCH'])
@require_auth('worker', 'platform_admin')
def update_worker_endpoint(worker_id):
    sess = _current_session()
    if sess['role'] == 'worker' and sess['user_id'] != worker_id:
        return jsonify({'error': 'You can only update your own worker profile.'}), 403

    data = request.get_json() or {}
    if (data.get('latitude') is not None or data.get('longitude') is not None) and not geocoding_service.is_valid_coordinates(data.get('latitude'), data.get('longitude')):
        return jsonify({'error': 'Invalid latitude/longitude coordinates.'}), 400

    if sess['role'] == 'worker':
        # Workers cannot escalate their own confirmation status via profile PATCH
        data = {k: v for k, v in data.items() if k != 'status'}

    updated = database.update_worker(worker_id, data)
    if not updated:
        return jsonify({'error': 'Worker not found'}), 404
    return jsonify({'success': True, 'worker': database.redact_worker_for_viewer(updated, sess['role'], is_owner=(sess['role'] == 'worker'))})


@app.route('/api/workers/<worker_id>/confirm', methods=['POST'])
@require_auth('employer', 'platform_admin')
def confirm_worker_direct_endpoint(worker_id):
    sess = _current_session()
    data = request.get_json() or {}
    job_id = data.get('job_id')
    if job_id and sess['role'] == 'employer':
        job = database.get_job_by_id(job_id)
        if not job or sess['user_id'] not in (job.get('employer_id'), job.get('admin_id')):
            return jsonify({'error': 'You can only confirm workers for your own jobs.'}), 403

    worker = database.get_worker_by_id(worker_id)
    if not worker:
        return jsonify({'error': 'Worker not found'}), 404

    agreed_daily_wage = _parse_float_arg(data.get('agreed_daily_wage'))
    res = database.confirm_worker_direct(worker_id, job_id=job_id, agreed_daily_wage=agreed_daily_wage)
    return jsonify(res)


@app.route('/api/workers/<worker_id>/applications', methods=['GET'])
@require_auth('worker', 'platform_admin')
def list_worker_applications(worker_id):
    sess = _current_session()
    if sess['role'] == 'worker' and sess['user_id'] != worker_id:
        return jsonify({'error': 'You can only view your own job applications.'}), 403
    apps = database.get_worker_applications(worker_id)
    return jsonify(apps)


@app.route('/api/workers/<worker_id>/history', methods=['GET'])
@require_auth('worker', 'platform_admin')
def get_worker_history_endpoint(worker_id):
    sess = _current_session()
    if sess['role'] == 'worker' and sess['user_id'] != worker_id:
        return jsonify({'error': 'You can only view your own work history.'}), 403
    return jsonify(database.get_worker_work_history(worker_id))


# --- JOBS ROUTES ---

@app.route('/api/jobs', methods=['GET'])
def list_jobs():
    sess = _current_session()
    status = _sanitize_str(request.args.get('status', ''), 40)
    query = _sanitize_str(request.args.get('q', ''), 100)
    location = _sanitize_str(request.args.get('location', ''), 100)
    skill = _sanitize_str(request.args.get('skill', ''), 80)
    mine = request.args.get('mine', '').strip().lower() in ('1', 'true', 'yes')
    emp_id = sess['user_id'] if (mine and sess and sess['role'] == 'employer') else None

    ref_lat = _parse_float_arg(request.args.get('lat'))
    ref_lng = _parse_float_arg(request.args.get('lng'))
    radius_km = _parse_float_arg(request.args.get('radius_km'))

    # Auto-attach authenticated worker's stored reference point when lat/lng not overridden
    if ref_lat is None and ref_lng is None and sess and sess['role'] == 'worker' and not location:
        worker = database.get_worker_by_id(sess['user_id'])
        if worker and geocoding_service.is_valid_coordinates(worker.get('latitude'), worker.get('longitude')):
            ref_lat = worker.get('latitude')
            ref_lng = worker.get('longitude')

    is_pa = bool(sess and sess['role'] == 'platform_admin')
    include_mod = bool(is_pa or (mine and sess and sess['role'] == 'employer'))
    jobs = database.get_jobs(
        status=status or None,
        query=query or None,
        location=location or None,
        skill=skill or None,
        employer_id=emp_id,
        ref_lat=ref_lat,
        ref_lng=ref_lng,
        radius_km=radius_km,
        include_moderated=include_mod
    )
    return jsonify([_sanitize_job_for_viewer(j, sess) for j in jobs])


@app.route('/api/jobs/<job_id>', methods=['GET'])
def get_job(job_id):
    sess = _current_session()
    is_pa = bool(sess and sess['role'] == 'platform_admin')
    jobs = database.get_jobs(include_moderated=True)
    match = next((j for j in jobs if j['id'] == job_id), None)
    if not match:
        return jsonify({'error': 'Job not found'}), 404

    is_owner = bool(sess and sess['role'] == 'employer' and sess['user_id'] in (match.get('employer_id'), match.get('admin_id')))
    if match.get('status') in ('suspended', 'removed') and not (is_owner or is_pa):
        return jsonify({'error': 'Job not found'}), 404

    out = _sanitize_job_for_viewer(match, sess)
    if is_owner or is_pa:
        raw_workers = database.get_job_workers(job_id)
        out['workers'] = [database.redact_worker_for_viewer(w, sess['role'], is_linked_to_viewer=True) for w in raw_workers]
    return jsonify(out)


@app.route('/api/jobs', methods=['POST'])
@require_auth('employer', 'platform_admin')
def post_job():
    sess = _current_session()
    data = request.get_json() or {}
    work_type = _sanitize_str(data.get('work_type', ''), 100)
    job_title = _sanitize_str(data.get('job_title') or data.get('title') or work_type, 120)
    site_address = _sanitize_str(data.get('site_address', ''), 240)
    if not (work_type or job_title) or not site_address:
        return jsonify({'error': 'Job title/category and site address are required'}), 400

    try:
        worker_count = int(data.get('worker_count', 3))
        if worker_count < 1 or worker_count > 500:
            return jsonify({'error': 'worker_count must be between 1 and 500'}), 400
    except (TypeError, ValueError):
        return jsonify({'error': 'worker_count must be a valid integer'}), 400

    safe_payload = dict(data)
    safe_payload['work_type'] = work_type or job_title
    safe_payload['job_title'] = job_title
    safe_payload['site_address'] = site_address
    safe_payload['worker_count'] = worker_count
    safe_payload['working_hours'] = _sanitize_str(data.get('working_hours', ''), 100)
    safe_payload['job_desc'] = _sanitize_str(data.get('job_desc', ''), 1000)
    safe_payload['special_req'] = _sanitize_str(data.get('special_req', ''), 500)
    safe_payload['district'] = _sanitize_str(data.get('district', ''), 100)
    if sess['role'] == 'employer':
        safe_payload['employer_id'] = sess['user_id']
        safe_payload['admin_id'] = sess['user_id']
    elif not safe_payload.get('employer_id'):
        safe_payload['employer_id'] = sess['user_id']
        safe_payload['admin_id'] = sess['user_id']

    new_job = database.create_job(safe_payload)
    is_duplicate = bool(new_job.pop('duplicate', False))
    return jsonify({
        'success': True,
        'duplicate': is_duplicate,
        'message': 'Job already exists (duplicate prevented).' if is_duplicate else 'Job posted successfully!',
        'job': _sanitize_job_for_viewer(new_job, sess)
    }), 200 if is_duplicate else 201


def _employer_owns_job(sess: dict, job: dict) -> bool:
    if sess['role'] == 'platform_admin':
        return True
    if sess['role'] == 'employer':
        return sess['user_id'] in (job.get('employer_id'), job.get('admin_id'))
    return False


@app.route('/api/jobs/<job_id>', methods=['PUT', 'PATCH'])
@require_auth('employer', 'platform_admin')
def update_job_endpoint(job_id):
    sess = _current_session()
    job = database.get_job_by_id(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only update your own job postings.'}), 403

    data = request.get_json() or {}
    try:
        updated = database.update_job(job_id, data)
        return jsonify({'success': True, 'job': _sanitize_job_for_viewer(updated, sess)})
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 409


@app.route('/api/jobs/<job_id>/complete', methods=['POST'])
@require_auth('employer', 'platform_admin')
def complete_job_endpoint(job_id):
    sess = _current_session()
    job = database.get_job_by_id(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only mark your own job postings as completed.'}), 403

    res = database.complete_job(job_id)
    return jsonify(res)


@app.route('/api/jobs/<job_id>', methods=['DELETE'])
@require_auth('employer', 'platform_admin')
def delete_job_endpoint(job_id):
    sess = _current_session()
    job = database.get_job_by_id(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only delete your own job postings.'}), 403

    database.delete_job(job_id)
    return jsonify({'success': True, 'deleted_id': job_id})


# --- APPLICATION WORKFLOW ROUTES ---

@app.route('/api/jobs/<job_id>/apply', methods=['POST'])
@require_auth('worker')
def apply_job(job_id):
    sess = _current_session()
    data = request.get_json() or {}
    worker_id = data.get('worker_id') or sess['user_id']

    if worker_id != sess['user_id'] or str(worker_id).startswith('PENDING-'):
        return jsonify({'error': 'Complete your worker registration first before applying.'}), 403

    try:
        res = database.apply_for_job(job_id, worker_id)
        return jsonify(res)
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400 if 'no longer' not in str(ve) else 409


@app.route('/api/employer/applications', methods=['GET'])
@app.route('/api/jobs/<job_id>/applications', methods=['GET'])
@require_auth('employer', 'platform_admin')
def list_employer_applications_endpoint(job_id=None):
    sess = _current_session()
    status = _sanitize_str(request.args.get('status', ''), 40) or None
    q_job = job_id or _sanitize_str(request.args.get('job_id', ''), 40) or None

    if q_job and sess['role'] == 'employer':
        job = database.get_job_by_id(q_job)
        if not job or not _employer_owns_job(sess, job):
            return jsonify({'error': 'You can only view applications for your own jobs.'}), 403

    emp_filter = sess['user_id'] if sess['role'] == 'employer' else None
    rows = database.get_employer_applications(employer_id=emp_filter, job_id=q_job, status=status)
    return jsonify([database.redact_worker_for_viewer(r, sess['role'], is_linked_to_viewer=True) for r in rows])


@app.route('/api/applications/<int:app_id>/decision', methods=['POST'])
@app.route('/api/applications/<int:app_id>', methods=['PATCH'])
@require_auth('employer', 'platform_admin')
def decide_application_endpoint(app_id):
    sess = _current_session()
    data = request.get_json() or {}
    new_status = _sanitize_str(data.get('status', ''), 30)
    note = _sanitize_str(data.get('note', ''), 300)
    agreed_daily_wage = _parse_float_arg(data.get('agreed_daily_wage'))
    if not new_status:
        return jsonify({'error': 'status is required (Pending, Accepted, Rejected, Completed)'}), 400

    try:
        updated = database.review_application(
            app_id, new_status, actor_role=sess['role'], actor_id=sess['user_id'],
            note=note, agreed_daily_wage=agreed_daily_wage
        )
        return jsonify({'success': True, 'application': updated})
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        code = 409 if 'CAPACITY_EXCEEDED' in str(ve) or 'withdrew' in str(ve) else 400
        return jsonify({'error': str(ve).replace('CAPACITY_EXCEEDED: ', '')}), code


@app.route('/api/applications/<int:app_id>/withdraw', methods=['POST'])
@require_auth('worker')
def withdraw_application_endpoint(app_id):
    sess = _current_session()
    try:
        updated = database.review_application(
            app_id, 'Withdrawn', actor_role='worker', actor_id=sess['user_id']
        )
        return jsonify({'success': True, 'application': updated})
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 409


@app.route('/api/jobs/<job_id>/workers/<worker_id>/confirm', methods=['POST'])
@require_auth('employer', 'platform_admin')
def confirm_worker_endpoint(job_id, worker_id):
    sess = _current_session()
    job = database.get_job_by_id(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only confirm applicants for your own job.'}), 403
    data = request.get_json(silent=True) or {}
    agreed_daily_wage = _parse_float_arg(data.get('agreed_daily_wage'))
    try:
        res = database.confirm_worker(
            job_id, worker_id, actor_role=sess['role'], actor_id=sess['user_id'],
            agreed_daily_wage=agreed_daily_wage
        )
        return jsonify(res)
    except ValueError as ve:
        code = 409 if 'CAPACITY_EXCEEDED' in str(ve) else 400
        return jsonify({'error': str(ve).replace('CAPACITY_EXCEEDED: ', '')}), code


# --- JOB INVITATIONS ROUTES ---

@app.route('/api/jobs/<job_id>/invite', methods=['POST'])
@require_auth('employer', 'platform_admin')
def invite_worker_to_job_endpoint(job_id):
    sess = _current_session()
    job = database.get_job_by_id(job_id)
    if not job:
        return jsonify({'error': 'Job not found'}), 404
    if not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only invite workers to your own job postings.'}), 403

    data = request.get_json() or {}
    worker_id = _sanitize_str(data.get('worker_id', ''), 40)
    message = _sanitize_str(data.get('message', ''), 500)
    if not worker_id:
        return jsonify({'error': 'worker_id is required'}), 400

    try:
        inv = database.create_job_invitation(job_id, sess['user_id'], worker_id, message=message)
        return jsonify({'success': True, 'invitation': inv}), 200 if inv.get('duplicate') else 201
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        code = 409 if 'CAPACITY_EXCEEDED' in str(ve) else 400
        return jsonify({'error': str(ve).replace('CAPACITY_EXCEEDED: ', '')}), code


@app.route('/api/workers/<worker_id>/invitations', methods=['GET'])
@require_auth('worker', 'platform_admin')
def list_worker_invitations_endpoint(worker_id):
    sess = _current_session()
    if sess['role'] == 'worker' and sess['user_id'] != worker_id:
        return jsonify({'error': 'You can only view your own job invitations.'}), 403
    return jsonify(database.get_worker_invitations(worker_id))


@app.route('/api/invitations/<int:invite_id>/respond', methods=['POST'])
@require_auth('worker')
def respond_invitation_endpoint(invite_id):
    sess = _current_session()
    data = request.get_json() or {}
    decision = _sanitize_str(data.get('decision', ''), 20)
    if decision not in ('Accepted', 'Declined'):
        return jsonify({'error': "decision must be 'Accepted' or 'Declined'"}), 400

    try:
        inv = database.respond_to_job_invitation(invite_id, sess['user_id'], decision)
        return jsonify({'success': True, 'invitation': inv})
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        code = 409 if 'CAPACITY_EXCEEDED' in str(ve) or 'already' in str(ve) else 400
        return jsonify({'error': str(ve).replace('CAPACITY_EXCEEDED: ', '')}), code


# --- NOTIFICATIONS & REAL-TIME SSE ROUTES ---

def _notif_scope_for_session(sess: dict, explicit_type: str = None):
    if sess['role'] == 'worker':
        return 'worker', sess['user_id']
    if sess['role'] == 'employer':
        return 'admin', sess['user_id']
    return (explicit_type or 'admin'), None


@app.route('/api/notifications', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def list_notifications():
    sess = _current_session()
    target_type, target_id = _notif_scope_for_session(sess, request.args.get('type', 'admin'))
    try:
        database.check_and_send_upcoming_job_reminders(
            hours_ahead=24,
            employer_id=sess['user_id'] if sess['role'] == 'employer' else None
        )
    except Exception:
        pass
    since_id = int(request.args.get('since', 0) or 0)
    unread_only = request.args.get('unread_only', '').strip().lower() in ('1', 'true', 'yes')
    limit = int(request.args.get('limit', 50) or 50)
    notifs = database.get_notifications(
        recipient_type=target_type,
        recipient_id=target_id,
        since_id=since_id,
        unread_only=unread_only,
        limit=limit
    )
    return jsonify(notifs)


@app.route('/api/notifications/summary', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def notification_summary_endpoint():
    sess = _current_session()
    target_type, target_id = _notif_scope_for_session(sess, request.args.get('type', 'admin'))
    try:
        database.check_and_send_upcoming_job_reminders(
            hours_ahead=24,
            employer_id=sess['user_id'] if sess['role'] == 'employer' else None
        )
    except Exception:
        pass
    limit = int(request.args.get('limit', 40) or 40)
    unread_only = request.args.get('unread_only', '').strip().lower() in ('1', 'true', 'yes')
    notifs = database.get_notifications(
        recipient_type=target_type,
        recipient_id=target_id,
        since_id=0,
        unread_only=unread_only,
        limit=limit
    )
    unread_count = database.get_unread_notification_count(target_type, target_id)
    return jsonify({
        'unread_count': unread_count,
        'notifications': notifs,
        'providers': sms_service.get_notification_provider_status()
    })


@app.route('/api/notifications/stream', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def notifications_sse_stream():
    sess = _current_session()
    target_type, target_id = _notif_scope_for_session(sess, request.args.get('type', 'admin'))
    last_id_raw = request.headers.get('Last-Event-ID') or request.args.get('last_id') or '0'
    try:
        last_id = int(last_id_raw)
    except ValueError:
        last_id = 0
    once_mode = request.args.get('once', '').strip().lower() in ('1', 'true', 'yes')

    try:
        database.check_and_send_upcoming_job_reminders(
            hours_ahead=24,
            employer_id=sess['user_id'] if sess['role'] == 'employer' else None
        )
    except Exception:
        pass

    sub_entry = notification_broker.subscribe(target_type, target_id or 'all')

    @stream_with_context
    def event_stream():
        _, _, q = sub_entry
        highest_sent_id = last_id
        try:
            yield "retry: 3000\n\n"
            # Replay missed notifications on connect / connection recovery
            missed = database.get_notifications(
                recipient_type=target_type,
                recipient_id=target_id,
                since_id=last_id,
                limit=100
            )
            for item in missed:
                nid = int(item.get('id') or 0)
                if nid > highest_sent_id:
                    highest_sent_id = nid
                yield f"id: {nid}\nevent: notification\ndata: {json.dumps(item)}\n\n"

            if once_mode:
                return

            started_at = time.time()
            # Keep single stream bounded to ~55s so WSGI proxies/workers recycle cleanly & EventSource recovers via Last-Event-ID
            while (time.time() - started_at) < 55:
                try:
                    live_item = q.get(timeout=15)
                    ev_name = live_item.pop('_sse_event', 'notification')
                    if ev_name == 'notification':
                        nid = int(live_item.get('id') or 0)
                        if nid <= highest_sent_id:
                            continue
                        highest_sent_id = nid
                        yield f"id: {nid}\nevent: notification\ndata: {json.dumps(live_item)}\n\n"
                    else:
                        yield f"event: {ev_name}\ndata: {json.dumps(live_item)}\n\n"
                except queue.Empty:
                    yield ": heartbeat\n\n"
        finally:
            notification_broker.unsubscribe(sub_entry)

    headers = {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'Connection': 'keep-alive',
        'X-Accel-Buffering': 'no'
    }
    return Response(event_stream(), headers=headers)


@app.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def read_notification(notif_id):
    sess = _current_session()
    target_type, target_id = _notif_scope_for_session(sess)
    try:
        found = database.mark_notification_read(notif_id, recipient_type=target_type, recipient_id=target_id)
        if not found:
            return jsonify({'error': 'Notification not found'}), 404
        return jsonify({'success': True})
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403


@app.route('/api/notifications/read-all', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def read_all_notifications():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    target_type, target_id = _notif_scope_for_session(sess, data.get('type') or data.get('target_role') or 'admin')
    database.mark_all_notifications_read(target_type, recipient_id=target_id)
    return jsonify({'success': True})


@app.route('/api/notifications/check-reminders', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def check_reminders_endpoint():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    hours_ahead = int(data.get('hours_ahead', 24) or 24)
    emp_id = sess['user_id'] if sess['role'] == 'employer' else None
    sent = database.check_and_send_upcoming_job_reminders(hours_ahead=hours_ahead, employer_id=emp_id)
    return jsonify({'success': True, 'reminders_created': len(sent)})


@app.route('/api/notifications/<int:notif_id>/retry', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def retry_notification_endpoint(notif_id):
    sess = _current_session()
    try:
        res = database.retry_notification_delivery(notif_id, actor_role=sess['role'], actor_id=sess['user_id'])
        return jsonify(res)
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404


# --- EXPANDED DOMAIN ROUTES (WITH STRICT RBAC & PRIVACY) ---

@app.route('/api/messages', methods=['GET', 'POST'])
@require_auth('worker', 'employer', 'platform_admin')
def messages_endpoint():
    sess = _current_session()
    if request.method == 'GET':
        if sess['role'] == 'platform_admin' and request.args.get('user_id'):
            user_type = request.args.get('user_type', 'worker')
            user_id = request.args.get('user_id', '')
        else:
            user_type = sess['role']
            user_id = sess['user_id']
        return jsonify(database.get_messages(user_type, user_id))

    data = request.get_json(silent=True) or {}
    sender_type = sess['role'] if sess['role'] != 'platform_admin' else _sanitize_str(data.get('sender_type', 'platform_admin'), 30)
    sender_id = sess['user_id'] if sess['role'] != 'platform_admin' else _sanitize_str(data.get('sender_id', sess['user_id']), 40)
    receiver_type = _sanitize_str(data.get('receiver_type', ''), 30)
    receiver_id = _sanitize_str(data.get('receiver_id', ''), 40)
    body = _sanitize_str(data.get('body', ''), 1000)

    if not receiver_type or not receiver_id or not body:
        return jsonify({'error': 'receiver_type, receiver_id, and body are required'}), 400
    try:
        msg = database.send_message(sender_type, sender_id, receiver_type, receiver_id, body, job_id=data.get('job_id'))
        return jsonify({'success': True, 'message': msg}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/messages/conversations', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def message_conversations_endpoint():
    sess = _current_session()
    user_type = sess['role']
    user_id = sess['user_id']
    if sess['role'] == 'platform_admin' and request.args.get('user_id'):
        user_type = _sanitize_str(request.args.get('user_type', 'worker'), 30)
        user_id = _sanitize_str(request.args.get('user_id', ''), 40)
    threads = database.get_chat_threads(user_type, user_id)
    total_unread = sum(int(t.get('unread_count') or 0) for t in threads)
    return jsonify({'threads': threads, 'total_unread': total_unread})


@app.route('/api/messages/thread', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def message_thread_endpoint():
    sess = _current_session()
    partner_type = _sanitize_str(request.args.get('partner_type', ''), 30)
    partner_id = _sanitize_str(request.args.get('partner_id', ''), 40)
    job_id = _sanitize_str(request.args.get('job_id', ''), 40) or None
    try:
        since_id = int(request.args.get('since_id', '0') or '0')
    except ValueError:
        since_id = 0
    if not partner_type or not partner_id:
        return jsonify({'error': 'partner_type and partner_id are required'}), 400
    try:
        msgs = database.get_conversation_messages(
            sess['role'], sess['user_id'], partner_type, partner_id,
            job_id=job_id, since_id=since_id
        )
        return jsonify({'messages': msgs})
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/messages/read', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def mark_messages_read_endpoint():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    partner_type = _sanitize_str(data.get('partner_type', ''), 30)
    partner_id = _sanitize_str(data.get('partner_id', ''), 40)
    job_id = _sanitize_str(data.get('job_id', ''), 40) or None
    if not partner_type or not partner_id:
        return jsonify({'error': 'partner_type and partner_id are required'}), 400
    res = database.mark_conversation_read(sess['role'], sess['user_id'], partner_type, partner_id, job_id=job_id)
    return jsonify({'success': True, **res})


@app.route('/api/messages/stream', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def messages_sse_stream():
    sess = _current_session()
    partner_type = _sanitize_str(request.args.get('partner_type', ''), 30)
    partner_id = _sanitize_str(request.args.get('partner_id', ''), 40)
    last_id_raw = request.headers.get('Last-Event-ID') or request.args.get('since_id') or '0'
    try:
        since_id = int(last_id_raw)
    except ValueError:
        since_id = 0
    once_mode = request.args.get('once', '').strip().lower() in ('1', 'true', 'yes')

    if partner_type and partner_id:
        try:
            missed = database.get_conversation_messages(sess['role'], sess['user_id'], partner_type, partner_id, since_id=since_id, limit=100)
        except (PermissionError, ValueError) as exc:
            code = 403 if isinstance(exc, PermissionError) else 400
            return jsonify({'error': str(exc)}), code
    else:
        all_msgs = database.get_messages(sess['role'], sess['user_id'])
        missed = [m for m in reversed(all_msgs) if int(m.get('id') or 0) > since_id]

    sub_entry = chat_broker.subscribe(sess['role'], sess['user_id'])

    @stream_with_context
    def event_stream():
        _, _, q = sub_entry
        highest_id = since_id
        try:
            yield "retry: 2500\n\n"
            for m in missed:
                mid = int(m.get('id') or 0)
                if mid > highest_id:
                    highest_id = mid
                yield f"id: {mid}\nevent: chat_message\ndata: {json.dumps(m)}\n\n"

            if once_mode:
                return

            started_at = time.time()
            while (time.time() - started_at) < 55:
                try:
                    ev_obj = q.get(timeout=15)
                    ev_type = ev_obj.get('event')
                    if ev_type == 'chat_message':
                        msg = ev_obj.get('message') or {}
                        if partner_type and partner_id:
                            p_norm = 'employer' if partner_type == 'admin' else partner_type
                            is_pair = (
                                (msg.get('sender_type') == p_norm and msg.get('sender_id') == partner_id) or
                                (msg.get('receiver_type') == p_norm and msg.get('receiver_id') == partner_id)
                            )
                            if not is_pair:
                                continue
                        mid = int(msg.get('id') or 0)
                        if mid <= highest_id:
                            continue
                        highest_id = mid
                        yield f"id: {mid}\nevent: chat_message\ndata: {json.dumps(msg)}\n\n"
                    elif ev_type == 'chat_read':
                        yield f"event: chat_read\ndata: {json.dumps(ev_obj)}\n\n"
                except queue.Empty:
                    yield ": heartbeat\n\n"
        finally:
            chat_broker.unsubscribe(sub_entry)

    headers = {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        'Connection': 'keep-alive',
        'X-Accel-Buffering': 'no'
    }
    return Response(event_stream(), headers=headers)


@app.route('/api/attendance', methods=['GET', 'POST'])
@require_auth('worker', 'employer', 'platform_admin')
def attendance_endpoint():
    sess = _current_session()
    if request.method == 'GET':
        job_id = request.args.get('job_id')
        worker_id = request.args.get('worker_id')
        employer_id = None
        if sess['role'] == 'worker':
            worker_id = sess['user_id']
        elif sess['role'] == 'employer':
            employer_id = sess['user_id']
            if job_id:
                job = database.get_job_by_id(job_id)
                if not job or not _employer_owns_job(sess, job):
                    return jsonify({'error': 'Access denied for this job attendance.'}), 403
        return jsonify(database.get_attendance(
            job_id=job_id,
            worker_id=worker_id,
            employer_id=employer_id,
            redact_coords=(sess['role'] == 'employer')
        ))

    if sess['role'] not in ('employer', 'platform_admin'):
        return jsonify({'error': 'Only employers or platform admins can record manual attendance.'}), 403

    data = request.get_json(silent=True) or {}
    if not data.get('job_id') or not data.get('worker_id') or not data.get('work_date'):
        return jsonify({'error': 'job_id, worker_id, and work_date are required'}), 400

    job = database.get_job_by_id(data['job_id'])
    if not job or not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only record attendance for your own jobs.'}), 403

    rec = database.record_attendance(
        data['job_id'], data['worker_id'], _sanitize_str(data['work_date'], 20),
        status=_sanitize_str(data.get('status', 'Present'), 30),
        marked_by=sess['user_id'],
        notes=_sanitize_str(data.get('notes', ''), 300)
    )
    return jsonify({'success': True, 'attendance': rec}), 201


@app.route('/api/attendance/qr', methods=['POST'])
@require_auth('employer', 'platform_admin')
def generate_attendance_qr_endpoint():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    job_id = _sanitize_str(data.get('job_id', ''), 40)
    if not job_id:
        return jsonify({'error': 'job_id is required'}), 400
    work_date = _sanitize_str(data.get('work_date', ''), 20) or None
    ttl_minutes = int(data.get('ttl_minutes', 120) or 120)
    try:
        qr = database.create_attendance_qr(
            job_id, sess['user_id'],
            work_date=work_date,
            ttl_minutes=ttl_minutes,
            actor_role=sess['role']
        )
        return jsonify({'success': True, 'qr': qr}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/attendance/check-in', methods=['POST'])
@require_auth('worker')
def worker_check_in_endpoint():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    job_id = _sanitize_str(data.get('job_id', ''), 40)
    if not job_id:
        return jsonify({'error': 'job_id is required'}), 400
    work_date = _sanitize_str(data.get('work_date', ''), 20) or None
    method = _sanitize_str(data.get('method', 'worker_self'), 20)
    qr_token = _sanitize_str(data.get('qr_token', ''), 80) or None
    notes = _sanitize_str(data.get('notes', ''), 300)
    try:
        rec = database.worker_check_in(
            job_id, sess['user_id'],
            work_date=work_date, method=method, qr_token=qr_token,
            latitude=data.get('latitude'), longitude=data.get('longitude'),
            notes=notes
        )
        return jsonify({'success': True, 'attendance': rec}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        msg = str(ve)
        status_code = 409 if msg.startswith('DUPLICATE_CHECK_IN') else 400
        return jsonify({'error': msg}), status_code


@app.route('/api/attendance/check-out', methods=['POST'])
@require_auth('worker')
def worker_check_out_endpoint():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    job_id = _sanitize_str(data.get('job_id', ''), 40)
    if not job_id:
        return jsonify({'error': 'job_id is required'}), 400
    work_date = _sanitize_str(data.get('work_date', ''), 20) or None
    method = _sanitize_str(data.get('method', ''), 20) or None
    qr_token = _sanitize_str(data.get('qr_token', ''), 80) or None
    notes = _sanitize_str(data.get('notes', ''), 300)
    try:
        rec = database.worker_check_out(
            job_id, sess['user_id'],
            work_date=work_date, method=method, qr_token=qr_token,
            latitude=data.get('latitude'), longitude=data.get('longitude'),
            notes=notes
        )
        return jsonify({'success': True, 'attendance': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        msg = str(ve)
        status_code = 409 if msg.startswith('DUPLICATE_CHECK_OUT') else 400
        return jsonify({'error': msg}), status_code


@app.route('/api/attendance/<int:att_id>/decision', methods=['POST'])
@require_auth('employer', 'platform_admin')
def decide_attendance_endpoint(att_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    decision = _sanitize_str(data.get('decision', ''), 20)
    status = _sanitize_str(data.get('status', ''), 20) or None
    notes = _sanitize_str(data.get('notes', ''), 300)
    if not decision:
        return jsonify({'error': 'decision (Approved or Rejected) is required'}), 400
    try:
        rec = database.decide_attendance(
            att_id, sess['role'], sess['user_id'],
            decision=decision, status=status, notes=notes
        )
        return jsonify({'success': True, 'attendance': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/wages', methods=['GET', 'POST'])
@require_auth('worker', 'employer', 'platform_admin')
def wages_endpoint():
    sess = _current_session()
    if request.method == 'GET':
        job_id = _sanitize_str(request.args.get('job_id', ''), 40) or None
        worker_id = _sanitize_str(request.args.get('worker_id', ''), 40) or None
        status_filter = _sanitize_str(request.args.get('status', ''), 30) or None
        employer_id = None

        if sess['role'] == 'worker':
            worker_id = sess['user_id']
        elif sess['role'] == 'employer':
            employer_id = sess['user_id']
            if job_id:
                job = database.get_job_by_id(job_id)
                if not job or not _employer_owns_job(sess, job):
                    return jsonify({'error': 'Access denied for this job wages.'}), 403
        return jsonify(database.get_wages(
            worker_id=worker_id, job_id=job_id, employer_id=employer_id, status=status_filter
        ))

    if sess['role'] not in ('employer', 'platform_admin'):
        return jsonify({'error': 'Only employers or platform admins can create wage records.'}), 403

    data = request.get_json(silent=True) or {}
    job_id = _sanitize_str(data.get('job_id', ''), 40)
    worker_id = _sanitize_str(data.get('worker_id', ''), 40)
    work_date = _sanitize_str(data.get('work_date', ''), 20)
    if not job_id or not worker_id or not work_date:
        return jsonify({'error': 'job_id, worker_id, and work_date are required'}), 400

    job = database.get_job_by_id(job_id)
    if not job or not _employer_owns_job(sess, job):
        return jsonify({'error': 'You can only manage wages for your own jobs.'}), 403

    try:
        daily_wage = _parse_float_arg(data.get('daily_wage'))
        days_worked = _parse_float_arg(data.get('days_worked'))
        agreed_amount = _parse_float_arg(data.get('agreed_amount'))
        bonus_amount = _parse_float_arg(data.get('bonus_amount')) or 0.0
        deduction_amount = _parse_float_arg(data.get('deduction_amount')) or 0.0
        if daily_wage is None and agreed_amount is None:
            return jsonify({'error': 'daily_wage or agreed_amount is required'}), 400
    except (TypeError, ValueError):
        return jsonify({'error': 'Wage, days, bonus, and deduction values must be valid numbers.'}), 400

    try:
        rec = database.create_wage_record(
            job_id=job_id,
            worker_id=worker_id,
            work_date=work_date,
            agreed_amount=agreed_amount,
            daily_wage=daily_wage,
            days_worked=1.0 if days_worked is None else days_worked,
            bonus_amount=bonus_amount,
            deduction_amount=deduction_amount,
            employer_id=sess['user_id'] if sess['role'] == 'employer' else (data.get('employer_id') or job.get('employer_id')),
            work_completed=bool(data.get('work_completed', False)),
            approval_status=_sanitize_str(data.get('approval_status', 'Pending'), 20) or 'Pending',
            approved_by=sess['user_id'],
            notes=_sanitize_str(data.get('notes', ''), 300),
        )
        return jsonify({'success': True, 'wage': rec}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/wages/summary', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def wages_summary_endpoint():
    sess = _current_session()
    w_id = sess['user_id'] if sess['role'] == 'worker' else (_sanitize_str(request.args.get('worker_id', ''), 40) or None)
    e_id = sess['user_id'] if sess['role'] == 'employer' else (_sanitize_str(request.args.get('employer_id', ''), 40) or None)
    return jsonify(database.get_wage_and_payment_summary(worker_id=w_id, employer_id=e_id))


@app.route('/api/wages/calculate', methods=['POST'])
@require_auth('employer', 'platform_admin')
def calculate_wages_endpoint():
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    job_id = _sanitize_str(data.get('job_id', ''), 40)
    if not job_id:
        return jsonify({'error': 'job_id is required'}), 400
    try:
        res = database.calculate_job_wages_from_attendance(job_id, sess['role'], sess['user_id'])
        return jsonify({'success': True, **res}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/wages/<int:wage_id>/approve', methods=['POST'])
@require_auth('employer', 'platform_admin')
def approve_wage_endpoint(wage_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    work_completed = bool(data.get('work_completed', True))
    notes = _sanitize_str(data.get('notes', ''), 300)
    try:
        rec = database.approve_wage_record(
            wage_id, sess['role'], sess['user_id'],
            work_completed=work_completed, notes=notes
        )
        return jsonify({'success': True, 'wage': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/payments/config', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def payments_config_endpoint():
    return jsonify(payment_service.get_payment_gateway_status())


@app.route('/api/payments', methods=['GET', 'POST'])
@require_auth('worker', 'employer', 'platform_admin')
def payments_endpoint():
    sess = _current_session()
    if request.method == 'GET':
        worker_id = _sanitize_str(request.args.get('worker_id', ''), 40) or None
        employer_id = _sanitize_str(request.args.get('employer_id', ''), 40) or None
        job_id = _sanitize_str(request.args.get('job_id', ''), 40) or None
        status_filter = _sanitize_str(request.args.get('status', ''), 30) or None
        if sess['role'] == 'worker':
            worker_id = sess['user_id']
            employer_id = None
        elif sess['role'] == 'employer':
            employer_id = sess['user_id']
        rows = database.get_payments(
            worker_id=worker_id, employer_id=employer_id, job_id=job_id,
            status=status_filter, include_sensitive=False
        )
        return jsonify(rows)

    return _handle_initiate_payment(sess)


@app.route('/api/payments/initiate', methods=['POST'])
@require_auth('employer', 'platform_admin')
def initiate_payment_endpoint():
    return _handle_initiate_payment(_current_session())


def _handle_initiate_payment(sess: dict):
    if sess['role'] not in ('employer', 'platform_admin'):
        return jsonify({'error': 'Only employers or platform admins can initiate payments.'}), 403

    data = request.get_json(silent=True) or {}
    # Reject any attempt by a client to force Paid/Completed status directly
    req_status = str(data.get('status') or '').strip().lower()
    if req_status in ('paid', 'completed'):
        return jsonify({'error': 'Payments can only be marked Paid via backend gateway signature verification.'}), 400

    wage_id = data.get('wage_id')
    if wage_id is None or str(wage_id).strip() == '':
        return jsonify({'error': 'wage_id is required to initiate payment'}), 400
    try:
        wage_id_int = int(wage_id)
    except (TypeError, ValueError):
        return jsonify({'error': 'wage_id must be a valid integer'}), 400

    payment_method = _sanitize_str(data.get('payment_method', 'Razorpay'), 40) or 'Razorpay'
    use_gateway = bool(data.get('use_gateway', True))
    try:
        res = database.initiate_wage_payment(
            wage_id_int, sess['role'], sess['user_id'],
            payment_method=payment_method, use_gateway=use_gateway
        )
        return jsonify({'success': True, **res}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        msg = str(ve)
        status_code = 409 if msg.startswith('DUPLICATE_PAYMENT') else 400
        return jsonify({'error': msg.replace('DUPLICATE_PAYMENT: ', '')}), status_code


@app.route('/api/payments/<int:payment_id>/verify', methods=['POST'])
@require_auth('employer', 'platform_admin')
def verify_payment_endpoint(payment_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    order_id = _sanitize_str(data.get('razorpay_order_id') or data.get('gateway_order_id', ''), 80)
    gw_payment_id = _sanitize_str(data.get('razorpay_payment_id') or data.get('gateway_payment_id', ''), 80)
    signature = _sanitize_str(data.get('razorpay_signature') or data.get('gateway_signature', ''), 200)

    if not order_id or not gw_payment_id or not signature:
        return jsonify({'error': 'razorpay_order_id, razorpay_payment_id, and razorpay_signature are required for verification.'}), 400

    try:
        res = database.verify_gateway_payment(
            payment_id, sess['role'], sess['user_id'],
            gateway_order_id=order_id,
            gateway_payment_id=gw_payment_id,
            gateway_signature=signature
        )
        if not res.get('verified'):
            return jsonify({'success': False, 'verified': False, 'error': res.get('error'), 'payment': res.get('payment')}), 400
        return jsonify({'success': True, **res}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        msg = str(ve)
        code = 409 if msg.startswith('DUPLICATE_PAYMENT') else 400
        return jsonify({'error': msg.replace('DUPLICATE_PAYMENT: ', '')}), code


@app.route('/api/payments/<int:payment_id>/fail', methods=['POST'])
@require_auth('employer', 'platform_admin')
def fail_payment_endpoint(payment_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    reason = _sanitize_str(data.get('reason', 'Payment cancelled or failed at gateway'), 300)
    try:
        rec = database.mark_payment_failed(payment_id, sess['role'], sess['user_id'], reason=reason)
        return jsonify({'success': True, 'payment': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 409


@app.route('/api/webhooks/razorpay', methods=['POST'])
def razorpay_webhook_endpoint():
    raw_body = request.get_data() or b''
    sig = request.headers.get('X-Razorpay-Signature', '').strip()
    event_id = request.headers.get('X-Razorpay-Event-Id', '').strip()
    try:
        res = database.process_razorpay_webhook(raw_body, sig, event_id_header=event_id)
        return jsonify({'success': True, **res}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 401
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/reviews', methods=['GET', 'POST'])
@require_auth('worker', 'employer', 'platform_admin')
def reviews_endpoint():
    sess = _current_session()
    if request.method == 'GET':
        include_hidden = (sess['role'] == 'platform_admin') and (
            request.args.get('include_hidden', '').strip().lower() in ('1', 'true', 'yes')
        )
        return jsonify(database.get_reviews(
            target_type=_sanitize_str(request.args.get('target_type', ''), 30) or None,
            target_id=_sanitize_str(request.args.get('target_id', ''), 40) or None,
            job_id=_sanitize_str(request.args.get('job_id', ''), 40) or None,
            reviewer_id=_sanitize_str(request.args.get('reviewer_id', ''), 40) or None,
            include_hidden=include_hidden
        ))

    if sess['role'] not in ('worker', 'employer'):
        return jsonify({'error': 'Only workers and employers participating in completed jobs can submit reviews.'}), 403

    data = request.get_json(silent=True) or {}
    for req_field in ('target_type', 'target_id', 'job_id', 'rating'):
        if data.get(req_field) is None or str(data.get(req_field)).strip() == '':
            return jsonify({'error': f'{req_field} is required'}), 400

    try:
        rating = int(data['rating'])
    except (TypeError, ValueError):
        return jsonify({'error': 'Rating must be an integer between 1 and 5'}), 400
    if rating < 1 or rating > 5:
        return jsonify({'error': 'Rating must be between 1 and 5'}), 400

    try:
        rec = database.create_review(
            sess['role'], sess['user_id'],
            _sanitize_str(data['target_type'], 30),
            _sanitize_str(data['target_id'], 40),
            rating,
            comment=_sanitize_str(data.get('comment', ''), 500),
            job_id=_sanitize_str(data.get('job_id', ''), 40)
        )
        return jsonify({'success': True, 'review': rec}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        msg = str(ve)
        code = 409 if msg.startswith('DUPLICATE_REVIEW') else 400
        return jsonify({'error': msg.replace('DUPLICATE_REVIEW: ', '')}), code


@app.route('/api/admin/reviews', methods=['GET'])
@require_auth('platform_admin')
def admin_list_reviews_endpoint():
    return jsonify(database.get_reviews(
        target_type=_sanitize_str(request.args.get('target_type', ''), 30) or None,
        target_id=_sanitize_str(request.args.get('target_id', ''), 40) or None,
        include_hidden=True
    ))


@app.route('/api/reviews/<int:review_id>/moderate', methods=['PATCH', 'POST'])
@require_auth('platform_admin')
def moderate_review_endpoint(review_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    action = _sanitize_str(data.get('action', ''), 20)
    reason = _sanitize_str(data.get('reason', ''), 300)
    if not action:
        return jsonify({'error': "action ('hide' or 'restore') is required"}), 400
    try:
        rec = database.moderate_review(review_id, sess['role'], sess['user_id'], action, reason=reason, ip_address=_client_ip())
        return jsonify({'success': True, 'review': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


# --- DOCUMENT VERIFICATION ROUTES (PRIVATE STORAGE & ADMIN APPROVAL) ---

@app.route('/api/verifications/upload', methods=['POST'])
@require_auth('worker', 'employer')
def upload_verification_document_endpoint():
    sess = _current_session()
    if str(sess['user_id']).startswith('PENDING-'):
        return jsonify({'error': 'Complete your account registration before submitting documents.'}), 403

    uploaded_file = request.files.get('document') or request.files.get('file')
    if not uploaded_file or not uploaded_file.filename:
        return jsonify({'error': 'Verification document file is required.'}), 400

    doc_category = _sanitize_str(request.form.get('doc_category', 'identity'), 40).lower()
    doc_type = _sanitize_str(request.form.get('doc_type', 'aadhaar_card'), 50).lower()
    raw_doc_num = _sanitize_str(request.form.get('doc_number', ''), 40)

    if doc_category not in document_service.ALLOWED_DOC_CATEGORIES:
        return jsonify({'error': 'Invalid document category.'}), 400
    if doc_type not in document_service.ALLOWED_DOC_TYPES:
        return jsonify({'error': 'Invalid document type.'}), 400

    raw_bytes = uploaded_file.read()
    try:
        meta = document_service.validate_document_upload(
            uploaded_file.filename, raw_bytes, uploaded_file.mimetype or ''
        )
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400

    masked_num, num_hash = document_service.mask_identity_number(
        doc_type, raw_doc_num, secret_key=app.config.get('SECRET_KEY', '')
    )
    stored_name = document_service.save_private_document(raw_bytes, meta['ext'])
    try:
        rec = database.submit_verification_document(
            owner_type=sess['role'],
            owner_id=sess['user_id'],
            doc_category=doc_category,
            doc_type=doc_type,
            original_filename=meta['original_filename'],
            stored_filename=stored_name,
            mime_type=meta['mime_type'],
            file_size_bytes=meta['file_size_bytes'],
            file_sha256=meta['file_sha256'],
            doc_number_masked=masked_num,
            doc_number_hash=num_hash,
        )
        return jsonify({'success': True, 'verification': rec}), 201
    except Exception as exc:
        document_service.delete_private_document(stored_name)
        if isinstance(exc, LookupError):
            return jsonify({'error': str(exc)}), 404
        if isinstance(exc, PermissionError):
            return jsonify({'error': str(exc)}), 403
        if isinstance(exc, ValueError):
            return jsonify({'error': str(exc)}), 400
        raise


@app.route('/api/verifications/mine', methods=['GET'])
@require_auth('worker', 'employer')
def list_my_verifications_endpoint():
    sess = _current_session()
    return jsonify(database.get_verification_documents(
        owner_type=sess['role'],
        owner_id=sess['user_id']
    ))


@app.route('/api/verifications/<int:doc_id>/file', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def download_verification_file_endpoint(doc_id):
    sess = _current_session()
    doc = database.get_verification_document_by_id(doc_id, include_internal=True)
    if not doc:
        return jsonify({'error': 'Verification document not found.'}), 404

    viewer_role = 'employer' if sess['role'] == 'admin' else sess['role']
    is_owner = (viewer_role == doc.get('owner_type') and sess['user_id'] == doc.get('owner_id'))
    if not (sess['role'] == 'platform_admin' or is_owner):
        return jsonify({'error': 'You are not authorized to access this private verification document.'}), 403

    try:
        raw_bytes = document_service.read_private_document(doc['stored_filename'])
    except (FileNotFoundError, ValueError):
        return jsonify({'error': 'Document file is unavailable.'}), 404

    resp = make_response(raw_bytes)
    resp.headers['Content-Type'] = doc.get('mime_type') or 'application/octet-stream'
    resp.headers['Content-Disposition'] = f'inline; filename="{document_service.sanitize_filename(doc.get("original_filename"))}"'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'no-store, private'
    return resp


@app.route('/api/admin/verifications', methods=['GET'])
@require_auth('platform_admin')
def admin_list_verifications_endpoint():
    status_filter = _sanitize_str(request.args.get('status', ''), 30) or None
    owner_type = _sanitize_str(request.args.get('owner_type', ''), 30) or None
    return jsonify(database.get_verification_documents(owner_type=owner_type, status=status_filter))


@app.route('/api/admin/verifications/<int:doc_id>', methods=['PATCH', 'POST'])
@require_auth('platform_admin')
def admin_decide_verification_endpoint(doc_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    decision = _sanitize_str(data.get('status') or data.get('decision', ''), 30)
    reason = _sanitize_str(data.get('rejection_reason') or data.get('reason', ''), 400)
    if not decision:
        return jsonify({'error': 'status (Verified or Rejected) is required'}), 400
    try:
        rec = database.review_verification_document(
            doc_id, sess['role'], sess['user_id'],
            decision=decision, rejection_reason=reason, ip_address=_client_ip()
        )
        return jsonify({'success': True, 'verification': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/complaints', methods=['GET', 'POST'])
@require_auth('worker', 'employer', 'platform_admin')
def complaints_endpoint():
    sess = _current_session()
    if request.method == 'GET':
        status_filter = _sanitize_str(request.args.get('status', ''), 40) or None
        if sess['role'] == 'platform_admin':
            return jsonify(database.get_complaints(
                status=status_filter,
                job_id=_sanitize_str(request.args.get('job_id', ''), 40) or None
            ))
        # Non-admins ONLY see complaints they submitted themselves (never public or other accounts' complaints)
        viewer_role = 'employer' if sess['role'] == 'admin' else sess['role']
        own = database.get_complaints(
            status=status_filter,
            complainant_type=viewer_role,
            complainant_id=sess['user_id']
        )
        return jsonify(own)

    if sess['role'] not in ('worker', 'employer'):
        return jsonify({'error': 'Complaints must be filed by a registered worker or employer account.'}), 403
    if str(sess['user_id']).startswith(('PENDING-', 'ONBOARD-')):
        return jsonify({'error': 'Complete your account registration before submitting a complaint.'}), 403

    data = request.get_json(silent=True) or {}
    category = _sanitize_str(data.get('category', ''), 80)
    description = _sanitize_str(data.get('description', ''), 1500)
    if not category or not description:
        return jsonify({'error': 'category and description are required'}), 400

    try:
        rec = database.create_complaint(
            sess['role'], sess['user_id'],
            category, description,
            against_type=_sanitize_str(data.get('against_type', ''), 30) or None,
            against_id=_sanitize_str(data.get('against_id', ''), 40) or None,
            job_id=_sanitize_str(data.get('job_id', ''), 40) or None,
            payment_id=data.get('payment_id'),
            wage_id=data.get('wage_id'),
            related_type=_sanitize_str(data.get('related_type', ''), 40) or None,
            related_id=_sanitize_str(data.get('related_id', ''), 60) or None,
        )
        return jsonify({'success': True, 'complaint': rec}), 201
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except LookupError as le:
        return jsonify({'error': str(le)}), 404
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


@app.route('/api/complaints/<int:complaint_id>/evidence', methods=['POST'])
@require_auth('worker', 'employer', 'platform_admin')
def upload_complaint_evidence_endpoint(complaint_id):
    sess = _current_session()
    if str(sess['user_id']).startswith(('PENDING-', 'ONBOARD-')):
        return jsonify({'error': 'Complete account registration first.'}), 403

    uploaded_file = request.files.get('evidence') or request.files.get('document') or request.files.get('file')
    if not uploaded_file or not uploaded_file.filename:
        return jsonify({'error': 'Supporting evidence file is required.'}), 400

    raw_bytes = uploaded_file.read()
    try:
        meta = document_service.validate_document_upload(
            uploaded_file.filename, raw_bytes, uploaded_file.mimetype or ''
        )
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400

    caption = _sanitize_str(request.form.get('caption', ''), 250)
    stored_name = document_service.save_private_document(raw_bytes, meta['ext'])
    try:
        ev = database.attach_complaint_evidence(
            complaint_id=complaint_id,
            uploader_type=sess['role'],
            uploader_id=sess['user_id'],
            original_filename=meta['original_filename'],
            stored_filename=stored_name,
            mime_type=meta['mime_type'],
            file_size_bytes=meta['file_size_bytes'],
            file_sha256=meta['file_sha256'],
            caption=caption,
        )
        return jsonify({'success': True, 'evidence': ev}), 201
    except Exception as exc:
        document_service.delete_private_document(stored_name)
        if isinstance(exc, PermissionError):
            return jsonify({'error': str(exc)}), 403
        if isinstance(exc, LookupError):
            return jsonify({'error': str(exc)}), 404
        if isinstance(exc, ValueError):
            return jsonify({'error': str(exc)}), 400
        raise


@app.route('/api/complaints/evidence/<int:evidence_id>/file', methods=['GET'])
@require_auth('worker', 'employer', 'platform_admin')
def download_complaint_evidence_endpoint(evidence_id):
    sess = _current_session()
    ev = database.get_complaint_evidence_by_id(evidence_id, include_internal=True)
    if not ev:
        return jsonify({'error': 'Supporting evidence file not found.'}), 404

    viewer_role = 'employer' if sess['role'] == 'admin' else sess['role']
    is_owner = (viewer_role == ev.get('complainant_type') and sess['user_id'] == ev.get('complainant_id'))
    if not (sess['role'] == 'platform_admin' or is_owner):
        return jsonify({'error': 'You are not authorized to access this private complaint evidence.'}), 403

    try:
        raw_bytes = document_service.read_private_document(ev['stored_filename'])
    except (FileNotFoundError, ValueError):
        return jsonify({'error': 'Evidence file is unavailable.'}), 404

    resp = make_response(raw_bytes)
    resp.headers['Content-Type'] = ev.get('mime_type') or 'application/octet-stream'
    resp.headers['Content-Disposition'] = f'inline; filename="{document_service.sanitize_filename(ev.get("original_filename"))}"'
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Cache-Control'] = 'no-store, private'
    return resp


@app.route('/api/complaints/<int:complaint_id>', methods=['PATCH', 'POST'])
@app.route('/api/admin/complaints/<int:complaint_id>', methods=['PATCH', 'POST'])
@require_auth('platform_admin')
def resolve_complaint_endpoint(complaint_id):
    sess = _current_session()
    data = request.get_json(silent=True) or {}
    new_status = _sanitize_str(data.get('status', 'Resolved'), 40)
    notes = _sanitize_str(data.get('resolution_notes', ''), 1000)
    try:
        rec = database.update_complaint_status(
            complaint_id,
            new_status=new_status,
            resolution_notes=notes,
            actor_role=sess['role'],
            actor_id=sess['user_id'],
            ip_address=_client_ip()
        )
        if not rec:
            return jsonify({'error': 'Complaint not found'}), 404
        return jsonify({'success': True, 'complaint': rec}), 200
    except PermissionError as pe:
        return jsonify({'error': str(pe)}), 403
    except ValueError as ve:
        return jsonify({'error': str(ve)}), 400


# --- JSON ERROR HANDLERS FOR API ROUTES ---

@app.errorhandler(413)
def handle_413(err):
    if request.path.startswith('/api/'):
        max_mb = round(document_service.MAX_DOCUMENT_BYTES / (1024 * 1024), 1)
        return jsonify({'error': f'Uploaded file exceeds the maximum allowed size ({max_mb} MB).'}), 413
    return "Payload Too Large", 413


@app.errorhandler(404)
def handle_404(err):
    if request.path.startswith('/api/'):
        return jsonify({'error': 'API endpoint not found'}), 404
    return "Page not found", 404


@app.errorhandler(Exception)
def handle_unexpected_error(err):
    logger.exception("Unhandled error on %s", request.path)
    _report_server_error(request.path, err)
    if request.path.startswith('/api/'):
        return jsonify({'error': 'A database or server error occurred. Please try again.'}), 500
    return "Internal Server Error", 500


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    logger.info("Labour Link server starting on http://127.0.0.1:%s (env=%s)", port, 'production' if IS_PRODUCTION else 'development')
    app.run(host='0.0.0.0', port=port, debug=False)
