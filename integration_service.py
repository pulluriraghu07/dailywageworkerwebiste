import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import smtplib
import threading
import urllib.error
import urllib.request

import document_service
import geocoding_service
import payment_service
import sms_service


_CACHE_LOCK = threading.Lock()
_VERIFICATION_CACHE = {}

INTEGRATION_ORDER = (
    'sms_otp',
    'payment_gateway',
    'maps_location',
    'email_notifications',
    'document_storage',
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


_SENSITIVE_ENV_VARS = (
    'BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY',
    'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'WHATSAPP_CLOUD_API_TOKEN',
    'RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET',
    'GOOGLE_MAPS_API_KEY', 'GEOCODING_API_KEY', 'OPENCAGE_API_KEY',
    'LOCATIONIQ_API_KEY', 'SMTP_PASS', 'SECRET_KEY', 'FLASK_SECRET_KEY',
    'ADMIN_SETUP_TOKEN', 'DATABASE_URL',
)


def _sanitize_error_text(raw: str, secrets_to_scrub=()) -> str:
    text = str(raw or '').strip()
    if not text:
        return 'Configuration check failed.'
    all_secrets = list(secrets_to_scrub or ()) + [os.environ.get(k, '') for k in _SENSITIVE_ENV_VARS]
    for sec in all_secrets:
        s = str(sec or '').strip()
        if s and len(s) >= 6:
            text = text.replace(s, '***')
    text = re.sub(r'([?&](?:key|api_key|token|auth|secret)=)[^&\s]+', r'\1***', text, flags=re.IGNORECASE)
    text = re.sub(r'(Bearer|Basic|api-key)\s+[A-Za-z0-9._+/=-]+', r'\1 ***', text, flags=re.IGNORECASE)
    text = re.sub(r'https?://[^\s"\']+', '[external-endpoint]', text)
    return text[:220]


def _fingerprint(env_keys) -> str:
    parts = [f"{k}={os.environ.get(k, '')}" for k in sorted(env_keys)]
    return hashlib.sha256('\n'.join(parts).encode('utf-8')).hexdigest()


def clear_verification_cache():
    with _CACHE_LOCK:
        _VERIFICATION_CACHE.clear()


def _get_cached_result(integration_id: str, fp: str):
    with _CACHE_LOCK:
        entry = _VERIFICATION_CACHE.get(integration_id)
        if entry and entry.get('fingerprint') == fp:
            return dict(entry)
    return None


def _set_cached_result(integration_id: str, fp: str, ok: bool, provider: str, message: str):
    entry = {
        'fingerprint': fp,
        'ok': bool(ok),
        'provider': provider,
        'message': message,
        'tested_at': _now_iso(),
    }
    with _CACHE_LOCK:
        _VERIFICATION_CACHE[integration_id] = entry
    return dict(entry)


def _inspect_sms_otp() -> dict:
    sms_service.load_env()
    env_keys = (
        'BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY',
        'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER',
        'TWILIO_FROM_NUMBER', 'SMS_NOTIFICATIONS_ENABLED',
    )
    fp = _fingerprint(env_keys)
    st = sms_service.get_notification_provider_status()
    provs = st.get('providers', {})

    active_list = []
    if provs.get('brevo'):
        active_list.append('Brevo')
    if provs.get('fast2sms'):
        active_list.append('Fast2SMS')
    if provs.get('twofactor'):
        active_list.append('2Factor')
    if provs.get('twilio_sms'):
        active_list.append('Twilio')

    if st.get('sms_partial') and not active_list:
        return {
            'id': 'sms_otp',
            'name': 'SMS & OTP Verification',
            'status': 'Error',
            'operational': False,
            'active_provider': 'Twilio (Incomplete)',
            'required_env_vars': ['BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY', 'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER'],
            'message': 'Partial Twilio credentials detected. Provide TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_PHONE_NUMBER.',
            'last_tested_at': None,
            '_fp': fp,
        }

    if not active_list:
        return {
            'id': 'sms_otp',
            'name': 'SMS & OTP Verification',
            'status': 'Not Configured',
            'operational': False,
            'active_provider': 'None',
            'required_env_vars': ['BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY', 'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER'],
            'message': 'No SMS/OTP provider API key configured in Render environment variables.',
            'last_tested_at': None,
            '_fp': fp,
        }

    cached = _get_cached_result('sms_otp', fp)
    if cached:
        return {
            'id': 'sms_otp',
            'name': 'SMS & OTP Verification',
            'status': 'Connected' if cached['ok'] else 'Error',
            'operational': bool(cached['ok']),
            'active_provider': ', '.join(active_list),
            'required_env_vars': ['BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY', 'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER'],
            'message': cached['message'],
            'last_tested_at': cached['tested_at'],
            '_fp': fp,
        }

    return {
        'id': 'sms_otp',
        'name': 'SMS & OTP Verification',
        'status': 'Configured (Not Tested)',
        'operational': False,
        'active_provider': ', '.join(active_list),
        'required_env_vars': ['BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY', 'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER'],
        'message': f"Credentials set ({', '.join(active_list)}). Run configuration test to verify API connectivity.",
        'last_tested_at': None,
        '_fp': fp,
    }


def _inspect_payment_gateway() -> dict:
    env_keys = (
        'RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET',
        'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE', 'RAZORPAY_VERIFY_FETCH',
    )
    fp = _fingerprint(env_keys)
    cfg = payment_service.get_payment_gateway_config()
    has_id = bool(cfg.get('key_id'))
    has_sec = bool(cfg.get('key_secret'))

    if has_id ^ has_sec:
        return {
            'id': 'payment_gateway',
            'name': 'Razorpay Payment Gateway (Sandbox)',
            'status': 'Error',
            'operational': False,
            'sandbox_only': not cfg.get('allow_live'),
            'webhook_configured': bool(cfg.get('webhook_secret')),
            'active_provider': 'Razorpay (Incomplete)',
            'required_env_vars': ['RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE'],
            'message': 'Incomplete Razorpay configuration: both RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET are required.',
            'last_tested_at': None,
            '_fp': fp,
        }

    if cfg.get('mode') == 'live_blocked':
        return {
            'id': 'payment_gateway',
            'name': 'Razorpay Payment Gateway (Sandbox)',
            'status': 'Error',
            'operational': False,
            'sandbox_only': True,
            'webhook_configured': bool(cfg.get('webhook_secret')),
            'active_provider': 'Razorpay (Live Key Blocked)',
            'required_env_vars': ['RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE'],
            'message': 'Live key detected while PAYMENT_ALLOW_LIVE=false. Replace with rzp_test_... sandbox credentials.',
            'last_tested_at': None,
            '_fp': fp,
        }

    if not cfg.get('configured'):
        return {
            'id': 'payment_gateway',
            'name': 'Razorpay Payment Gateway (Sandbox)',
            'status': 'Not Configured',
            'operational': False,
            'sandbox_only': not cfg.get('allow_live'),
            'webhook_configured': False,
            'active_provider': 'None',
            'required_env_vars': ['RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE'],
            'message': 'RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET are not configured. Payments save as Pending without gateway checkout.',
            'last_tested_at': None,
            '_fp': fp,
        }

    provider_label = 'Razorpay Live' if cfg.get('mode') == 'live' else 'Razorpay Sandbox'
    cached = _get_cached_result('payment_gateway', fp)
    if cached:
        return {
            'id': 'payment_gateway',
            'name': 'Razorpay Payment Gateway (Sandbox)',
            'status': 'Connected' if cached['ok'] else 'Error',
            'operational': bool(cached['ok']),
            'sandbox_only': not cfg.get('allow_live'),
            'webhook_configured': bool(cfg.get('webhook_secret')),
            'active_provider': provider_label,
            'required_env_vars': ['RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE'],
            'message': cached['message'],
            'last_tested_at': cached['tested_at'],
            '_fp': fp,
        }

    return {
        'id': 'payment_gateway',
        'name': 'Razorpay Payment Gateway (Sandbox)',
        'status': 'Configured (Not Tested)',
        'operational': False,
        'sandbox_only': not cfg.get('allow_live'),
        'webhook_configured': bool(cfg.get('webhook_secret')),
        'active_provider': provider_label,
        'required_env_vars': ['RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE'],
        'message': f"{provider_label} credentials present. Run configuration test to verify API authentication.",
        'last_tested_at': None,
        '_fp': fp,
    }


def _inspect_maps_location() -> dict:
    env_keys = (
        'GEOCODING_PROVIDER', 'GOOGLE_MAPS_API_KEY', 'GEOCODING_API_KEY',
        'OPENCAGE_API_KEY', 'LOCATIONIQ_API_KEY', 'GEOCODING_NOMINATIM_ENABLED',
    )
    fp = _fingerprint(env_keys)
    geo = geocoding_service.get_geocoding_provider_status()
    ext = []
    if geo.get('google_maps'):
        ext.append('Google Maps')
    if geo.get('opencage'):
        ext.append('OpenCage')
    if geo.get('locationiq'):
        ext.append('LocationIQ')
    if geo.get('nominatim'):
        ext.append('Nominatim')

    if not ext:
        return {
            'id': 'maps_location',
            'name': 'Maps & Location Geocoding',
            'status': 'Not Configured',
            'operational': False,
            'active_provider': 'Built-in Pincode Fallback Only',
            'required_env_vars': ['GOOGLE_MAPS_API_KEY', 'OPENCAGE_API_KEY', 'LOCATIONIQ_API_KEY', 'GEOCODING_PROVIDER'],
            'message': 'No external Maps/Geocoding API key set. Deterministic Indian pincode fallback remains active.',
            'last_tested_at': None,
            '_fp': fp,
        }

    cached = _get_cached_result('maps_location', fp)
    if cached:
        return {
            'id': 'maps_location',
            'name': 'Maps & Location Geocoding',
            'status': 'Connected' if cached['ok'] else 'Error',
            'operational': bool(cached['ok']),
            'active_provider': ', '.join(ext),
            'required_env_vars': ['GOOGLE_MAPS_API_KEY', 'OPENCAGE_API_KEY', 'LOCATIONIQ_API_KEY', 'GEOCODING_PROVIDER'],
            'message': cached['message'],
            'last_tested_at': cached['tested_at'],
            '_fp': fp,
        }

    return {
        'id': 'maps_location',
        'name': 'Maps & Location Geocoding',
        'status': 'Configured (Not Tested)',
        'operational': False,
        'active_provider': ', '.join(ext),
        'required_env_vars': ['GOOGLE_MAPS_API_KEY', 'OPENCAGE_API_KEY', 'LOCATIONIQ_API_KEY', 'GEOCODING_PROVIDER'],
        'message': f"External provider configured ({', '.join(ext)}). Run configuration test to verify live lookup.",
        'last_tested_at': None,
        '_fp': fp,
    }


def _inspect_email_notifications() -> dict:
    sms_service.load_env()
    env_keys = (
        'EMAIL_NOTIFICATIONS_ENABLED', 'BREVO_API_KEY', 'BREVO_SENDER_EMAIL',
        'SMTP_HOST', 'SMTP_PORT', 'SMTP_USER', 'SMTP_PASS', 'SMTP_FROM_EMAIL',
        'SMTP_USE_TLS', 'SMTP_USE_SSL',
    )
    fp = _fingerprint(env_keys)
    st = sms_service.get_notification_provider_status()
    provs = st.get('providers', {})

    if not st.get('email_enabled'):
        return {
            'id': 'email_notifications',
            'name': 'Email Notifications',
            'status': 'Not Configured',
            'operational': False,
            'active_provider': 'Disabled',
            'required_env_vars': ['BREVO_API_KEY', 'BREVO_SENDER_EMAIL', 'SMTP_HOST', 'SMTP_USER', 'SMTP_PASS', 'EMAIL_NOTIFICATIONS_ENABLED'],
            'message': 'Email notifications are disabled (EMAIL_NOTIFICATIONS_ENABLED=false).',
            'last_tested_at': None,
            '_fp': fp,
        }

    if st.get('email_partial') and not provs.get('brevo'):
        return {
            'id': 'email_notifications',
            'name': 'Email Notifications',
            'status': 'Error',
            'operational': False,
            'active_provider': 'SMTP (Incomplete)',
            'required_env_vars': ['BREVO_API_KEY', 'BREVO_SENDER_EMAIL', 'SMTP_HOST', 'SMTP_USER', 'SMTP_PASS'],
            'message': 'Incomplete SMTP configuration. Provide SMTP_HOST, SMTP_USER, and SMTP_PASS.',
            'last_tested_at': None,
            '_fp': fp,
        }

    active = []
    if provs.get('brevo'):
        active.append('Brevo Email' if st.get('brevo_sender_configured') else 'Brevo (Add BREVO_SENDER_EMAIL)')
    if provs.get('smtp'):
        active.append('SMTP')

    if not st.get('email_configured'):
        return {
            'id': 'email_notifications',
            'name': 'Email Notifications',
            'status': 'Not Configured',
            'operational': False,
            'active_provider': 'None',
            'required_env_vars': ['BREVO_API_KEY', 'BREVO_SENDER_EMAIL', 'SMTP_HOST', 'SMTP_USER', 'SMTP_PASS'],
            'message': 'No email provider credentials configured in Render environment variables.',
            'last_tested_at': None,
            '_fp': fp,
        }

    cached = _get_cached_result('email_notifications', fp)
    if cached:
        return {
            'id': 'email_notifications',
            'name': 'Email Notifications',
            'status': 'Connected' if cached['ok'] else 'Error',
            'operational': bool(cached['ok']),
            'active_provider': ', '.join(active),
            'required_env_vars': ['BREVO_API_KEY', 'BREVO_SENDER_EMAIL', 'SMTP_HOST', 'SMTP_USER', 'SMTP_PASS'],
            'message': cached['message'],
            'last_tested_at': cached['tested_at'],
            '_fp': fp,
        }

    return {
        'id': 'email_notifications',
        'name': 'Email Notifications',
        'status': 'Configured (Not Tested)',
        'operational': False,
        'active_provider': ', '.join(active),
        'required_env_vars': ['BREVO_API_KEY', 'BREVO_SENDER_EMAIL', 'SMTP_HOST', 'SMTP_USER', 'SMTP_PASS'],
        'message': f"Credentials set ({', '.join(active)}). Run configuration test to verify email relay connectivity.",
        'last_tested_at': None,
        '_fp': fp,
    }


def _inspect_document_storage() -> dict:
    env_keys = ('PRIVATE_UPLOAD_DIR', 'MAX_DOCUMENT_BYTES', 'RENDER', 'RENDER_EXTERNAL_URL')
    fp = _fingerprint(env_keys)
    st = document_service.get_storage_status()

    if not st.get('non_public'):
        return {
            'id': 'document_storage',
            'name': 'Secure Document Storage',
            'status': 'Error',
            'operational': False,
            'active_provider': 'Misconfigured (Public Web Folder)',
            'required_env_vars': ['PRIVATE_UPLOAD_DIR', 'MAX_DOCUMENT_BYTES'],
            'message': 'PRIVATE_UPLOAD_DIR must not point inside static/ or templates/.',
            'last_tested_at': None,
            '_fp': fp,
        }

    if st.get('ephemeral_on_render'):
        return {
            'id': 'document_storage',
            'name': 'Secure Document Storage',
            'status': 'Error',
            'operational': False,
            'active_provider': 'Ephemeral Container Disk',
            'required_env_vars': ['PRIVATE_UPLOAD_DIR', 'MAX_DOCUMENT_BYTES'],
            'message': 'Running on Render without persistent PRIVATE_UPLOAD_DIR. Mount a Render Persistent Disk and set PRIVATE_UPLOAD_DIR.',
            'last_tested_at': None,
            '_fp': fp,
        }

    if not st.get('writable'):
        return {
            'id': 'document_storage',
            'name': 'Secure Document Storage',
            'status': 'Error',
            'operational': False,
            'active_provider': 'Private Disk (Unwritable)',
            'required_env_vars': ['PRIVATE_UPLOAD_DIR', 'MAX_DOCUMENT_BYTES'],
            'message': 'Configured private upload directory is not writable.',
            'last_tested_at': None,
            '_fp': fp,
        }

    provider_lbl = 'Private Persistent Disk' if st.get('custom_dir_configured') else 'Private Local Disk'
    cached = _get_cached_result('document_storage', fp)
    if cached:
        return {
            'id': 'document_storage',
            'name': 'Secure Document Storage',
            'status': 'Connected' if cached['ok'] else 'Error',
            'operational': bool(cached['ok']),
            'active_provider': provider_lbl,
            'required_env_vars': ['PRIVATE_UPLOAD_DIR', 'MAX_DOCUMENT_BYTES'],
            'message': cached['message'],
            'last_tested_at': cached['tested_at'],
            '_fp': fp,
        }

    return {
        'id': 'document_storage',
        'name': 'Secure Document Storage',
        'status': 'Configured (Not Tested)',
        'operational': False,
        'active_provider': provider_lbl,
        'required_env_vars': ['PRIVATE_UPLOAD_DIR', 'MAX_DOCUMENT_BYTES'],
        'message': f"Private non-public folder ready ({provider_lbl}). Run configuration test to verify read/write access.",
        'last_tested_at': None,
        '_fp': fp,
    }


def _strip_internal(item: dict) -> dict:
    out = dict(item)
    out.pop('_fp', None)
    return out


def get_all_integrations_status() -> list:
    inspectors = (
        _inspect_sms_otp,
        _inspect_payment_gateway,
        _inspect_maps_location,
        _inspect_email_notifications,
        _inspect_document_storage,
    )
    return [_strip_internal(fn()) for fn in inspectors]


def get_public_integration_summary() -> dict:
    """Safe non-secret status summary for /api/health."""
    items = get_all_integrations_status()
    return {
        item['id']: {
            'status': item['status'],
            'operational': item['operational'],
            'provider': item['active_provider'],
        }
        for item in items
    }


def test_integration(integration_id: str) -> dict:
    """Executes a real backend verification probe for the requested integration."""
    sms_service.load_env()
    target = str(integration_id or '').strip()

    if target == 'sms_otp':
        cur = _inspect_sms_otp()
        if cur['status'] in ('Not Configured', 'Error') and cur['active_provider'] in ('None', 'Twilio (Incomplete)'):
            return _strip_internal(cur)
        fp = cur['_fp']
        brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
        fast2sms_key = os.environ.get('FAST2SMS_API_KEY', '').strip()
        twofactor_key = os.environ.get('TWOFACTOR_API_KEY', '').strip()
        tw_sid = os.environ.get('TWILIO_ACCOUNT_SID', '').strip()
        tw_tok = os.environ.get('TWILIO_AUTH_TOKEN', '').strip()
        secrets_list = (brevo_key, fast2sms_key, twofactor_key, tw_sid, tw_tok)
        try:
            if brevo_key and not brevo_key.startswith('your_brevo'):
                req = urllib.request.Request(
                    'https://api.brevo.com/v3/account',
                    headers={'accept': 'application/json', 'api-key': brevo_key},
                    method='GET',
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        _set_cached_result('sms_otp', fp, True, 'Brevo', 'Brevo API authentication verified (real account check passed).')
                    else:
                        _set_cached_result('sms_otp', fp, False, 'Brevo', f"Brevo returned HTTP {resp.status}.")
            elif fast2sms_key and not fast2sms_key.startswith('your_fast2sms'):
                req = urllib.request.Request(
                    'https://www.fast2sms.com/dev/wallet',
                    headers={'authorization': fast2sms_key, 'accept': 'application/json'},
                    method='GET',
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    body = json.loads(resp.read().decode('utf-8') or '{}')
                    if body.get('return') is True:
                        _set_cached_result('sms_otp', fp, True, 'Fast2SMS', 'Fast2SMS API authentication verified.')
                    else:
                        _set_cached_result('sms_otp', fp, False, 'Fast2SMS', _sanitize_error_text(body.get('message') or 'Fast2SMS check rejected.', secrets_list))
            elif twofactor_key and not twofactor_key.startswith('your_'):
                req = urllib.request.Request(f"https://2factor.in/API/V1/{twofactor_key}/BAL/SMS", method='GET')
                with urllib.request.urlopen(req, timeout=8) as resp:
                    body = json.loads(resp.read().decode('utf-8') or '{}')
                    if str(body.get('Status', '')).lower() == 'success':
                        _set_cached_result('sms_otp', fp, True, '2Factor', '2Factor.in SMS API authentication verified.')
                    else:
                        _set_cached_result('sms_otp', fp, False, '2Factor', _sanitize_error_text(body.get('Details') or '2Factor check rejected.', secrets_list))
            else:
                b64 = base64.b64encode(f"{tw_sid}:{tw_tok}".encode('ascii')).decode('ascii')
                req = urllib.request.Request(
                    f"https://api.twilio.com/2010-04-01/Accounts/{tw_sid}.json",
                    headers={'Authorization': f'Basic {b64}'},
                    method='GET',
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        _set_cached_result('sms_otp', fp, True, 'Twilio', 'Twilio account authentication verified.')
                    else:
                        _set_cached_result('sms_otp', fp, False, 'Twilio', f"Twilio returned HTTP {resp.status}.")
        except urllib.error.HTTPError as he:
            _set_cached_result('sms_otp', fp, False, cur['active_provider'], f"Provider authentication failed (HTTP {he.code}).")
        except Exception as exc:
            _set_cached_result('sms_otp', fp, False, cur['active_provider'], _sanitize_error_text(exc, secrets_list))
        return _strip_internal(_inspect_sms_otp())

    if target == 'payment_gateway':
        cur = _inspect_payment_gateway()
        cfg = payment_service.get_payment_gateway_config()
        if not cfg.get('configured') or cfg.get('mode') == 'live_blocked' or (bool(cfg.get('key_id')) ^ bool(cfg.get('key_secret'))):
            return _strip_internal(cur)
        fp = cur['_fp']
        secrets_list = (cfg.get('key_secret'), cfg.get('webhook_secret'))
        try:
            payment_service._razorpay_request('GET', '/orders?count=1', cfg=cfg)
            mode_txt = 'Sandbox' if cfg.get('mode') != 'live' else 'Live'
            _set_cached_result('payment_gateway', fp, True, cur['active_provider'], f"Razorpay {mode_txt} API credentials verified via live /orders auth check (no charge created).")
        except Exception as exc:
            _set_cached_result('payment_gateway', fp, False, cur['active_provider'], _sanitize_error_text(exc, secrets_list))
        return _strip_internal(_inspect_payment_gateway())

    if target == 'maps_location':
        cur = _inspect_maps_location()
        if cur['status'] == 'Not Configured':
            return _strip_internal(cur)
        fp = cur['_fp']
        google_key = (os.environ.get('GOOGLE_MAPS_API_KEY') or os.environ.get('GEOCODING_API_KEY') or '').strip()
        opencage_key = os.environ.get('OPENCAGE_API_KEY', '').strip()
        locationiq_key = os.environ.get('LOCATIONIQ_API_KEY', '').strip()
        nominatim_on = os.environ.get('GEOCODING_NOMINATIM_ENABLED', '').strip().lower() in ('1', 'true', 'yes')
        secrets_list = (google_key, opencage_key, locationiq_key)
        probe_query = 'Hyderabad, Telangana, India'
        try:
            res = None
            if google_key:
                res = geocoding_service._geocode_google(probe_query, google_key)
            elif opencage_key:
                res = geocoding_service._geocode_opencage(probe_query, opencage_key)
            elif locationiq_key:
                res = geocoding_service._geocode_locationiq(probe_query, locationiq_key)
            elif nominatim_on:
                res = geocoding_service._geocode_nominatim(probe_query)

            if res and res.get('found'):
                _set_cached_result('maps_location', fp, True, res.get('provider') or cur['active_provider'], f"External geocoding verified ({res.get('provider')}).")
            else:
                _set_cached_result('maps_location', fp, False, cur['active_provider'], 'External geocoding provider rejected request or returned no coordinates.')
        except Exception as exc:
            _set_cached_result('maps_location', fp, False, cur['active_provider'], _sanitize_error_text(exc, secrets_list))
        return _strip_internal(_inspect_maps_location())

    if target == 'email_notifications':
        cur = _inspect_email_notifications()
        if cur['status'] in ('Not Configured', 'Error') and cur['active_provider'] in ('None', 'Disabled', 'SMTP (Incomplete)'):
            return _strip_internal(cur)
        fp = cur['_fp']
        brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
        smtp_host = os.environ.get('SMTP_HOST', '').strip()
        smtp_port = int(os.environ.get('SMTP_PORT', '587') or '587')
        smtp_user = os.environ.get('SMTP_USER', '').strip()
        smtp_pass = os.environ.get('SMTP_PASS', '').strip()
        secrets_list = (brevo_key, smtp_pass)
        try:
            if brevo_key and not brevo_key.startswith('your_brevo'):
                req = urllib.request.Request(
                    'https://api.brevo.com/v3/account',
                    headers={'accept': 'application/json', 'api-key': brevo_key},
                    method='GET',
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    if resp.status == 200:
                        sender_ok = bool(os.environ.get('BREVO_SENDER_EMAIL', '').strip())
                        if sender_ok:
                            _set_cached_result('email_notifications', fp, True, 'Brevo Email', 'Brevo Email API & sender address verified.')
                        else:
                            _set_cached_result('email_notifications', fp, False, 'Brevo Email', 'Brevo API key valid, but BREVO_SENDER_EMAIL is missing for transactional email alerts.')
                    else:
                        _set_cached_result('email_notifications', fp, False, 'Brevo Email', f"Brevo returned HTTP {resp.status}.")
            elif smtp_host and smtp_user and smtp_pass:
                use_ssl = os.environ.get('SMTP_USE_SSL', '').strip().lower() in ('1', 'true', 'yes') or smtp_port == 465
                if use_ssl:
                    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=8) as srv:
                        srv.login(smtp_user, smtp_pass)
                else:
                    with smtplib.SMTP(smtp_host, smtp_port, timeout=8) as srv:
                        srv.ehlo()
                        if os.environ.get('SMTP_USE_TLS', 'true').strip().lower() not in ('0', 'false', 'no'):
                            srv.starttls()
                            srv.ehlo()
                        srv.login(smtp_user, smtp_pass)
                _set_cached_result('email_notifications', fp, True, 'SMTP', 'SMTP server authentication verified (no test email sent).')
            else:
                _set_cached_result('email_notifications', fp, False, 'None', 'No valid email credentials configured.')
        except urllib.error.HTTPError as he:
            _set_cached_result('email_notifications', fp, False, cur['active_provider'], f"Email provider authentication failed (HTTP {he.code}).")
        except Exception as exc:
            _set_cached_result('email_notifications', fp, False, cur['active_provider'], _sanitize_error_text(exc, secrets_list))
        return _strip_internal(_inspect_email_notifications())

    if target == 'document_storage':
        cur = _inspect_document_storage()
        fp = cur['_fp']
        probe = document_service.verify_storage_health()
        if probe.get('ok'):
            _set_cached_result('document_storage', fp, True, cur['active_provider'], 'Private non-public storage verified (write/read/delete probe passed).')
        else:
            _set_cached_result('document_storage', fp, False, cur['active_provider'], probe.get('error') or 'Storage health probe failed.')
        return _strip_internal(_inspect_document_storage())

    raise ValueError(f"Unknown integration '{target}'.")


def test_all_integrations() -> list:
    return [test_integration(item_id) for item_id in INTEGRATION_ORDER]
