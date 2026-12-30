import base64
import hashlib
import hmac
import json
import os
import urllib.error
import urllib.request


RAZORPAY_API_BASE = 'https://api.razorpay.com/v1'


def get_payment_gateway_config() -> dict:
    """Reads payment gateway credentials strictly from environment variables."""
    key_id = os.environ.get('RAZORPAY_KEY_ID', '').strip()
    key_secret = os.environ.get('RAZORPAY_KEY_SECRET', '').strip()
    webhook_secret = os.environ.get('RAZORPAY_WEBHOOK_SECRET', '').strip()
    allow_live = os.environ.get('PAYMENT_ALLOW_LIVE', '').strip().lower() in ('1', 'true', 'yes')
    strict_fetch = os.environ.get('RAZORPAY_VERIFY_FETCH', '').strip().lower() in ('1', 'true', 'yes')

    is_live_key = key_id.startswith('rzp_live_')
    configured = bool(key_id and key_secret)
    if is_live_key and not allow_live:
        mode = 'live_blocked'
    elif configured:
        mode = 'live' if is_live_key else 'sandbox'
    else:
        mode = 'unconfigured'

    return {
        'provider': 'razorpay',
        'key_id': key_id,
        'key_secret': key_secret,
        'webhook_secret': webhook_secret,
        'configured': configured,
        'mode': mode,
        'is_live_key': is_live_key,
        'allow_live': allow_live,
        'strict_fetch': strict_fetch,
        'currency': 'INR',
    }


def get_payment_gateway_status() -> dict:
    """Public-safe gateway capability summary (never exposes key_secret or webhook_secret)."""
    cfg = get_payment_gateway_config()
    err_msg = None
    if cfg['mode'] == 'live_blocked':
        err_msg = 'Live Razorpay keys are blocked while PAYMENT_ALLOW_LIVE=false. Use sandbox test keys (rzp_test_...).'
    elif not cfg['configured']:
        err_msg = 'Payment gateway credentials (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET) are not configured.'
    return {
        'provider': cfg['provider'],
        'configured': cfg['configured'],
        'mode': cfg['mode'],
        'key_id': cfg['key_id'] if cfg['configured'] and cfg['mode'] != 'live_blocked' else '',
        'webhook_configured': bool(cfg['webhook_secret']),
        'currency': cfg['currency'],
        'real_money_blocked': not cfg['allow_live'],
        'error': err_msg,
    }


def _razorpay_request(method: str, path: str, payload: dict = None, cfg: dict = None) -> dict:
    cfg = cfg or get_payment_gateway_config()
    if not cfg['configured']:
        raise RuntimeError(
            'Payment gateway credentials (RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET) are not configured.'
        )
    if cfg['is_live_key'] and not cfg['allow_live']:
        raise RuntimeError(
            'Live Razorpay keys are blocked while PAYMENT_ALLOW_LIVE is disabled. Use rzp_test_ sandbox keys.'
        )

    auth_raw = f"{cfg['key_id']}:{cfg['key_secret']}".encode('utf-8')
    auth_b64 = base64.b64encode(auth_raw).decode('ascii')
    headers = {
        'Authorization': f'Basic {auth_b64}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    data_bytes = json.dumps(payload).encode('utf-8') if payload is not None else None
    req = urllib.request.Request(f"{RAZORPAY_API_BASE}{path}", data=data_bytes, headers=headers, method=method)

    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            body = resp.read().decode('utf-8')
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as he:
        err_body = ''
        try:
            err_body = he.read().decode('utf-8', errors='ignore')
            parsed = json.loads(err_body)
            desc = (parsed.get('error') or {}).get('description') or err_body
        except Exception:
            desc = err_body or str(he)
        raise RuntimeError(f"Razorpay API error ({he.code}): {desc}") from he
    except Exception as exc:
        raise RuntimeError(f"Payment gateway request failed: {exc}") from exc


def create_razorpay_order(amount_inr: float, receipt: str, notes: dict = None) -> dict:
    """Creates an order in Razorpay Sandbox/Test API (amount converted strictly to integer paise)."""
    amount_val = round(float(amount_inr), 2)
    if amount_val <= 0:
        raise ValueError('Payment amount must be greater than zero.')
    amount_paise = int(round(amount_val * 100))
    if amount_paise < 100:
        raise ValueError('Minimum payable gateway amount is ₹1.00 (100 paise).')

    payload = {
        'amount': amount_paise,
        'currency': 'INR',
        'receipt': str(receipt or '')[:40],
        'payment_capture': 1,
        'notes': {str(k): str(v)[:120] for k, v in (notes or {}).items()},
    }
    order = _razorpay_request('POST', '/orders', payload=payload)
    if not order or not order.get('id'):
        raise RuntimeError('Payment gateway returned an invalid order response.')
    return order


def fetch_razorpay_payment(gateway_payment_id: str) -> dict:
    """Fetches authoritative payment status from Razorpay API."""
    if not gateway_payment_id:
        raise ValueError('gateway_payment_id is required')
    return _razorpay_request('GET', f'/payments/{gateway_payment_id}')


def verify_razorpay_payment_signature(order_id: str, payment_id: str, signature: str, secret: str = None) -> bool:
    """Verifies Razorpay checkout signature: HMAC_SHA256(order_id|payment_id, RAZORPAY_KEY_SECRET)."""
    cfg = get_payment_gateway_config()
    sec = (secret if secret is not None else cfg['key_secret']).strip()
    if not (sec and order_id and payment_id and signature):
        return False
    msg = f"{order_id}|{payment_id}".encode('utf-8')
    expected = hmac.new(sec.encode('utf-8'), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature).strip())


def verify_razorpay_payment(
    order_id: str,
    payment_id: str,
    signature: str,
    expected_amount_inr: float = None
) -> dict:
    """
    Full backend verification of a Razorpay payment:
    1. Mandatory cryptographic HMAC-SHA256 signature verification.
    2. Optional server-to-server payment fetch check (enabled via RAZORPAY_VERIFY_FETCH=true)
       confirming order_id, currency, amount in paise, and captured/authorized status.
    """
    cfg = get_payment_gateway_config()
    if not cfg['configured']:
        return {'verified': False, 'reason': 'Payment gateway secret is not configured.'}
    if cfg['is_live_key'] and not cfg['allow_live']:
        return {'verified': False, 'reason': 'Live gateway keys are blocked in non-live mode.'}

    if not verify_razorpay_payment_signature(order_id, payment_id, signature, secret=cfg['key_secret']):
        return {'verified': False, 'reason': 'Invalid Razorpay payment signature.'}

    remote_payment = None
    if cfg['strict_fetch']:
        try:
            remote_payment = fetch_razorpay_payment(payment_id)
        except Exception as exc:
            return {'verified': False, 'reason': f'Unable to confirm payment with Razorpay API: {exc}'}

        if remote_payment.get('order_id') != order_id:
            return {'verified': False, 'reason': 'Gateway payment order_id mismatch.'}
        if str(remote_payment.get('status') or '').lower() not in ('captured', 'authorized'):
            return {'verified': False, 'reason': f"Gateway payment status is '{remote_payment.get('status')}', not captured."}
        if expected_amount_inr is not None:
            expected_paise = int(round(float(expected_amount_inr) * 100))
            if int(remote_payment.get('amount') or 0) != expected_paise:
                return {'verified': False, 'reason': 'Gateway payment amount mismatch.'}

    return {'verified': True, 'remote_payment': remote_payment}


def verify_razorpay_webhook_signature(raw_body: bytes, signature_header: str) -> bool:
    """Verifies Razorpay webhook X-Razorpay-Signature against RAZORPAY_WEBHOOK_SECRET."""
    cfg = get_payment_gateway_config()
    secret = cfg['webhook_secret']
    if not (secret and raw_body is not None and signature_header):
        return False
    expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature_header).strip())
