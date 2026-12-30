import os
import json
import smtplib
import urllib.request
import urllib.error
import urllib.parse
import base64
from email.message import EmailMessage

# Load .env file if present in the project directory
ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')

def load_env():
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
            print(f"Notice: Could not parse .env: {e}")

load_env()

def send_brevo_email(brevo_key: str, to_email: str, otp: str, sender_email: str = None) -> dict:
    """
    Sends a transactional OTP email using Brevo's v3 SMTP API.
    Brevo provides 300 free emails per day with zero DLT or telecom restrictions.
    """
    try:
        url = "https://api.brevo.com/v3/smtp/email"
        from_email = sender_email or to_email
        payload = json.dumps({
            "sender": {
                "name": "Labour Link Support",
                "email": from_email
            },
            "to": [
                {"email": to_email}
            ],
            "subject": f"Labour Link - Your OTP Verification Code is {otp}",
            "htmlContent": f"""
            <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 520px; margin: 0 auto; padding: 28px; background: #ffffff; border: 1px solid #e5e7eb; border-radius: 12px;">
                <div style="display: flex; align-items: center; margin-bottom: 20px;">
                    <span style="font-size: 28px; margin-right: 10px;">⚡</span>
                    <h2 style="margin: 0; color: #111827; font-size: 22px;">Labour Link Verification</h2>
                </div>
                <p style="color: #4b5563; font-size: 15px; line-height: 1.5;">
                    Use the 6-digit one-time password below to sign in or complete your registration on Labour Link:
                </p>
                <div style="background: #f8fafc; border: 2px dashed #f59e0b; border-radius: 10px; padding: 20px; text-align: center; margin: 24px 0;">
                    <span style="font-size: 34px; font-weight: 800; letter-spacing: 8px; color: #d97706; font-family: monospace;">{otp}</span>
                </div>
                <p style="color: #6b7280; font-size: 13px; line-height: 1.4; margin-bottom: 4px;">
                    ⏰ This code is valid for <strong>10 minutes</strong>.
                </p>
                <p style="color: #9ca3af; font-size: 12px; margin-top: 16px; border-top: 1px solid #f3f4f6; padding-top: 12px;">
                    If you did not request this OTP, you can safely ignore this email.
                </p>
            </div>
            """
        }).encode('utf-8')

        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "api-key": brevo_key,
                "Content-Type": "application/json",
                "Accept": "application/json"
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            res_body = json.loads(response.read().decode('utf-8'))
            msg_id = res_body.get('messageId')
            return {"delivered": True, "provider": "Brevo Email", "messageId": msg_id}
    except urllib.error.HTTPError as e:
        try:
            err_data = json.loads(e.read().decode('utf-8'))
            err_msg = err_data.get('message', f'HTTP {e.code}')
        except:
            err_msg = f'HTTP {e.code}: {e.reason}'
        return {"delivered": False, "provider": "Brevo Email", "error": err_msg}
    except Exception as e:
        return {"delivered": False, "provider": "Brevo Email", "error": str(e)}

def send_brevo_sms(brevo_key: str, clean_mobile: str, otp: str = None, content: str = None) -> dict:
    """
    Sends a transactional SMS using Brevo's v3 transactionalSMS API.
    Endpoint: https://api.brevo.com/v3/transactionalSMS/send
    """
    try:
        url = "https://api.brevo.com/v3/transactionalSMS/send"
        sender_name = os.environ.get('BREVO_SMS_SENDER', 'LabourLink').strip()
        # Sender must be alphanumeric and max 11 characters
        sender_name = "".join(c for c in sender_name if c.isalnum())[:11] or "LabourLink"

        recipient = f"91{clean_mobile}"
        sms_text = content or f"Your Labour Link verification code is {otp}. Valid for 10 minutes."

        payload = json.dumps({
            "sender": sender_name,
            "recipient": recipient,
            "content": sms_text[:320],
            "type": "transactional"
        }).encode('utf-8')

        req = urllib.request.Request(
            url,
            data=payload,
            headers={
                "api-key": brevo_key,
                "Content-Type": "application/json",
                "Accept": "application/json"
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            res_body = json.loads(response.read().decode('utf-8'))
            msg_id = res_body.get('messageId') or res_body.get('reference')
            return {
                "delivered": True,
                "provider": "Brevo",
                "message": f"Real SMS sent via Brevo to +91 {clean_mobile} (Message ID: {msg_id})",
                "retryable": False
            }
    except urllib.error.HTTPError as e:
        try:
            err_data = json.loads(e.read().decode('utf-8'))
            err_msg = err_data.get('message', f'HTTP {e.code}')
        except Exception:
            err_msg = f'HTTP {e.code}: {e.reason}'
        return {"delivered": False, "provider": "Brevo", "error": err_msg, "retryable": e.code >= 500 or e.code == 429}
    except Exception as e:
        return {"delivered": False, "provider": "Brevo", "error": str(e), "retryable": True}

def send_real_otp(mobile: str, otp: str, email: str = None) -> dict:
    """
    Attempts to send a real OTP via configured providers in order of preference:
    1. Brevo (Sendinblue) SMS & Email
    2. Fast2SMS (Indian Gateway)
    3. 2Factor.in (Indian Gateway)
    4. Twilio (Global SMS)
    Returns explicit error details when no SMS gateway is configured or delivery fails.
    """
    load_env() # Reload in case .env was recently created or updated
    clean_mobile = mobile.replace('+91', '').replace(' ', '').strip()

    # ----------------------------------------------------
    # 1. Check Brevo (Sendinblue) API
    # ----------------------------------------------------
    brevo_key = os.environ.get('BREVO_API_KEY')
    if brevo_key and brevo_key.strip() and not brevo_key.startswith('your_brevo'):
        brevo_key = brevo_key.strip()

        # A. Attempt Brevo Transactional SMS
        sms_result = send_brevo_sms(brevo_key, clean_mobile, otp)
        
        # B. Check if Brevo Email notification is also configured
        email_target = email or os.environ.get('BREVO_EMAIL_TO')
        sender_email = os.environ.get('BREVO_SENDER_EMAIL')
        email_result = None
        if email_target:
            email_result = send_brevo_email(brevo_key, email_target, otp, sender_email)

        # Evaluate combined result
        if sms_result.get('delivered'):
            if email_result and email_result.get('delivered'):
                return {
                    "delivered": True,
                    "provider": "Brevo (SMS + Email)",
                    "message": f"SMS sent to +91 {clean_mobile} and email sent to {email_target}"
                }
            return sms_result

        # If SMS failed (e.g. no SMS credits or DLT required), but email succeeded:
        if email_result and email_result.get('delivered'):
            return {
                "delivered": True,
                "provider": "Brevo Email",
                "message": f"OTP sent to {email_target} via Brevo! (Note: SMS returned: {sms_result.get('error')})"
            }

        # If SMS failed and no email succeeded
        return {
            "delivered": False,
            "provider": "Brevo",
            "error": sms_result.get('error', 'Brevo delivery failed')
        }

    # ----------------------------------------------------
    # 2. Check Fast2SMS
    # ----------------------------------------------------
    fast2sms_key = os.environ.get('FAST2SMS_API_KEY')
    if fast2sms_key and fast2sms_key.strip() and not fast2sms_key.startswith('your_fast2sms'):
        # Check Smart OTP endpoint first if OTP template ID is configured
        smart_otp_id = os.environ.get('FAST2SMS_OTP_ID')
        if smart_otp_id:
            try:
                url = "https://www.fast2sms.com/dev/otp/send"
                payload = json.dumps({
                    "mobile": clean_mobile,
                    "otp_id": smart_otp_id,
                    "otp": otp
                }).encode('utf-8')
                req = urllib.request.Request(
                    url,
                    data=payload,
                    headers={
                        "authorization": fast2sms_key.strip(),
                        "Content-Type": "application/json"
                    },
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=10) as response:
                    res_body = json.loads(response.read().decode('utf-8'))
                    if res_body.get('return'):
                        return {
                            "delivered": True,
                            "provider": "Fast2SMS (Smart OTP)",
                            "message": f"Real SMS sent to +91 {clean_mobile}"
                        }
            except Exception as e:
                print(f"Fast2SMS Smart OTP error: {e}")

        # Fallback to bulkV2 route
        try:
            url = "https://www.fast2sms.com/dev/bulkV2"
            payload = json.dumps({
                "variables_values": otp,
                "route": "otp",
                "numbers": clean_mobile
            }).encode('utf-8')

            req = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "authorization": fast2sms_key.strip(),
                    "Content-Type": "application/json"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                res_body = json.loads(response.read().decode('utf-8'))
                if res_body.get('return'):
                    return {
                        "delivered": True,
                        "provider": "Fast2SMS",
                        "message": f"Real SMS sent to +91 {clean_mobile}"
                    }
                else:
                    return {
                        "delivered": False,
                        "provider": "Fast2SMS",
                        "error": str(res_body.get('message', 'Fast2SMS returned an error'))
                    }
        except urllib.error.HTTPError as e:
            try:
                err_data = json.loads(e.read().decode('utf-8'))
                err_msg = err_data.get('message', f'HTTP {e.code}')
            except:
                err_msg = f'HTTP {e.code}: {e.reason}'
            return {"delivered": False, "provider": "Fast2SMS", "error": err_msg}
        except Exception as e:
            return {"delivered": False, "provider": "Fast2SMS", "error": str(e)}

    # ----------------------------------------------------
    # 3. Check 2Factor.in
    # ----------------------------------------------------
    twofactor_key = os.environ.get('TWOFACTOR_API_KEY')
    if twofactor_key and twofactor_key.strip() and not twofactor_key.startswith('your_2factor'):
        try:
            url = f"https://2factor.in/v1/API/SMS/{twofactor_key.strip()}/SMS/{clean_mobile}/{otp}/LabourLink"
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=10) as response:
                res_body = json.loads(response.read().decode('utf-8'))
                if res_body.get('Status') == 'Success':
                    return {
                        "delivered": True,
                        "provider": "2Factor",
                        "message": f"Real SMS sent to +91 {clean_mobile}"
                    }
                else:
                    return {
                        "delivered": False,
                        "provider": "2Factor",
                        "error": str(res_body.get('Details', 'Error from 2Factor'))
                    }
        except Exception as e:
            return {"delivered": False, "provider": "2Factor", "error": str(e)}

    # ----------------------------------------------------
    # 4. Check Twilio
    # ----------------------------------------------------
    account_sid = os.environ.get('TWILIO_ACCOUNT_SID')
    auth_token = os.environ.get('TWILIO_AUTH_TOKEN')
    from_number = os.environ.get('TWILIO_PHONE_NUMBER') or os.environ.get('TWILIO_FROM_NUMBER')

    if account_sid and auth_token and from_number:
        try:
            url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Messages.json"
            to_number = f"+91{clean_mobile}" if not clean_mobile.startswith('+') else clean_mobile
            body_text = f"Your Labour Link verification code is {otp}. Valid for 10 minutes."

            post_data = urllib.parse.urlencode({
                "To": to_number,
                "From": from_number,
                "Body": body_text
            }).encode('utf-8')

            auth_str = f"{account_sid}:{auth_token}"
            b64_auth = base64.b64encode(auth_str.encode('ascii')).decode('ascii')

            req = urllib.request.Request(
                url,
                data=post_data,
                headers={"Authorization": f"Basic {b64_auth}"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as response:
                return {
                    "delivered": True,
                    "provider": "Twilio",
                    "message": f"Real SMS sent via Twilio to {to_number}"
                }
        except Exception as e:
            return {"delivered": False, "provider": "Twilio", "error": str(e)}

    is_prod = bool(os.environ.get('RENDER') or os.environ.get('FLASK_ENV', '').lower() == 'production')
    if not is_prod and os.environ.get('OTP_DEV_MODE', '').strip().lower() in ('1', 'true', 'yes'):
        masked = ('XXXXXX' + clean_mobile[-4:]) if len(clean_mobile) >= 4 else 'XXXXXX'
        print(f"[DEV OTP] +91 {masked} -> check local test harness")

    return {
        "delivered": False,
        "provider": "none",
        "error": "SMS delivery provider is not configured on this server."
    }


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, '').strip().lower() in ('1', 'true', 'yes', 'approved')


def _clean_indian_mobile(mobile: str) -> str:
    digits = ''.join(ch for ch in str(mobile or '') if ch.isdigit())
    if len(digits) == 12 and digits.startswith('91'):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith('0'):
        digits = digits[1:]
    elif len(digits) > 10:
        digits = digits[-10:]
    return digits


def get_notification_provider_status() -> dict:
    load_env()
    twilio_sid = os.environ.get('TWILIO_ACCOUNT_SID', '').strip()
    twilio_tok = os.environ.get('TWILIO_AUTH_TOKEN', '').strip()
    twilio_phone = (os.environ.get('TWILIO_PHONE_NUMBER') or os.environ.get('TWILIO_FROM_NUMBER') or '').strip()
    twilio_sms = bool(twilio_sid and twilio_tok and twilio_phone)
    twilio_partial = bool(any([twilio_sid, twilio_tok, twilio_phone]) and not twilio_sms)

    brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
    brevo_ok = bool(brevo_key and not brevo_key.startswith('your_brevo'))
    brevo_sender = os.environ.get('BREVO_SENDER_EMAIL', '').strip()

    fast2sms_key = os.environ.get('FAST2SMS_API_KEY', '').strip()
    fast2sms_ok = bool(fast2sms_key and not fast2sms_key.startswith('your_fast2sms'))

    twofactor_key = os.environ.get('TWOFACTOR_API_KEY', '').strip()
    twofactor_ok = bool(twofactor_key and not twofactor_key.startswith('your_'))

    has_sms_creds = bool(twilio_sms or brevo_ok or fast2sms_ok or twofactor_ok)
    has_wa_meta = bool(os.environ.get('WHATSAPP_CLOUD_API_TOKEN', '').strip() and os.environ.get('WHATSAPP_PHONE_NUMBER_ID', '').strip())
    has_wa_twilio = bool(twilio_sid and twilio_tok and os.environ.get('TWILIO_WHATSAPP_NUMBER', '').strip())

    smtp_host = os.environ.get('SMTP_HOST', '').strip()
    smtp_user = os.environ.get('SMTP_USER', '').strip()
    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
    smtp_ok = bool(smtp_host and smtp_user and smtp_pass)
    smtp_partial = bool(any([smtp_host, smtp_user, smtp_pass]) and not smtp_ok)

    email_flag_raw = os.environ.get('EMAIL_NOTIFICATIONS_ENABLED', '').strip().lower()
    email_enabled = False if email_flag_raw in ('0', 'false', 'no') else True
    email_ok = bool(email_enabled and (brevo_ok or smtp_ok))

    return {
        'sms_configured': has_sms_creds,
        'sms_partial': twilio_partial,
        'sms_approved': _env_truthy('SMS_NOTIFICATIONS_ENABLED'),
        'whatsapp_configured': has_wa_meta or has_wa_twilio,
        'whatsapp_approved': _env_truthy('WHATSAPP_NOTIFICATIONS_ENABLED'),
        'email_configured': email_ok,
        'email_enabled': email_enabled,
        'email_partial': smtp_partial,
        'brevo_sender_configured': bool(brevo_sender),
        'providers': {
            'twilio_sms': twilio_sms,
            'brevo': brevo_ok,
            'fast2sms': fast2sms_ok,
            'twofactor': twofactor_ok,
            'whatsapp_meta': has_wa_meta,
            'whatsapp_twilio': has_wa_twilio,
            'smtp': smtp_ok,
        },
    }


def send_real_sms_message(mobile: str, message_text: str, user_consented: bool = False) -> dict:
    """Sends a real notification SMS only with explicit user consent and approved SMS provider credentials."""
    if not user_consented:
        return {"delivered": False, "status": "skipped_unconsented", "provider": "none", "error": "User has not opted in to SMS alerts.", "retryable": False}

    load_env()
    if not _env_truthy('SMS_NOTIFICATIONS_ENABLED'):
        return {"delivered": False, "status": "skipped_unconfigured", "provider": "none", "error": "SMS notifications are not enabled/approved (SMS_NOTIFICATIONS_ENABLED).", "retryable": False}

    clean_mobile = _clean_indian_mobile(mobile)
    if len(clean_mobile) != 10:
        return {"delivered": False, "status": "failed", "provider": "none", "error": "Invalid recipient mobile number.", "retryable": False}

    # 1. Twilio SMS
    sid = os.environ.get('TWILIO_ACCOUNT_SID', '').strip()
    token = os.environ.get('TWILIO_AUTH_TOKEN', '').strip()
    from_num = (os.environ.get('TWILIO_PHONE_NUMBER') or os.environ.get('TWILIO_FROM_NUMBER') or '').strip()
    if sid and token and from_num:
        try:
            url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
            post_data = urllib.parse.urlencode({"To": f"+91{clean_mobile}", "From": from_num, "Body": message_text[:320]}).encode('utf-8')
            b64_auth = base64.b64encode(f"{sid}:{token}".encode('ascii')).decode('ascii')
            req = urllib.request.Request(url, data=post_data, headers={"Authorization": f"Basic {b64_auth}"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = json.loads(resp.read().decode('utf-8'))
                return {"delivered": True, "status": "sent", "provider": "Twilio SMS", "messageId": body.get('sid'), "retryable": False}
        except urllib.error.HTTPError as e:
            return {"delivered": False, "status": "failed", "provider": "Twilio SMS", "error": f"HTTP {e.code}", "retryable": e.code >= 500 or e.code == 429}
        except Exception as e:
            return {"delivered": False, "status": "failed", "provider": "Twilio SMS", "error": str(e), "retryable": True}

    # 2. Brevo Transactional SMS
    brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
    if brevo_key and not brevo_key.startswith('your_brevo'):
        res = send_brevo_sms(brevo_key, clean_mobile, content=message_text)
        res['status'] = 'sent' if res.get('delivered') else 'failed'
        return res

    # 3. Fast2SMS (quick/DLT transactional route if configured)
    fast2sms_key = os.environ.get('FAST2SMS_API_KEY', '').strip()
    if fast2sms_key and not fast2sms_key.startswith('your_fast2sms'):
        try:
            payload = json.dumps({"route": "q", "message": message_text[:160], "numbers": clean_mobile}).encode('utf-8')
            req = urllib.request.Request(
                "https://www.fast2sms.com/dev/bulkV2",
                data=payload,
                headers={"authorization": fast2sms_key, "Content-Type": "application/json"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode('utf-8'))
                if data.get('return'):
                    return {"delivered": True, "status": "sent", "provider": "Fast2SMS", "retryable": False}
                return {"delivered": False, "status": "failed", "provider": "Fast2SMS", "error": str(data.get('message')), "retryable": False}
        except urllib.error.HTTPError as e:
            return {"delivered": False, "status": "failed", "provider": "Fast2SMS", "error": f"HTTP {e.code}", "retryable": e.code >= 500 or e.code == 429}
        except Exception as e:
            return {"delivered": False, "status": "failed", "provider": "Fast2SMS", "error": str(e), "retryable": True}

    return {"delivered": False, "status": "skipped_unconfigured", "provider": "none", "error": "No approved SMS gateway credentials configured.", "retryable": False}


def send_real_whatsapp_message(mobile: str, message_text: str, user_consented: bool = False, template_name: str = None) -> dict:
    """Sends a real WhatsApp notification via Meta Cloud API or Twilio WhatsApp with consent & approval checks."""
    if not user_consented:
        return {"delivered": False, "status": "skipped_unconsented", "provider": "none", "error": "User has not opted in to WhatsApp alerts.", "retryable": False}

    load_env()
    if not _env_truthy('WHATSAPP_NOTIFICATIONS_ENABLED'):
        return {"delivered": False, "status": "skipped_unconfigured", "provider": "none", "error": "WhatsApp notifications are not enabled/approved (WHATSAPP_NOTIFICATIONS_ENABLED).", "retryable": False}

    clean_mobile = _clean_indian_mobile(mobile)
    if len(clean_mobile) != 10:
        return {"delivered": False, "status": "failed", "provider": "none", "error": "Invalid recipient mobile number.", "retryable": False}

    # 1. Meta WhatsApp Cloud API
    wa_token = os.environ.get('WHATSAPP_CLOUD_API_TOKEN', '').strip()
    wa_phone_id = os.environ.get('WHATSAPP_PHONE_NUMBER_ID', '').strip()
    if wa_token and wa_phone_id:
        try:
            url = f"https://graph.facebook.com/v19.0/{wa_phone_id}/messages"
            tpl = template_name or os.environ.get('WHATSAPP_TEMPLATE_NAME', '').strip()
            if tpl:
                body_obj = {
                    "messaging_product": "whatsapp",
                    "to": f"91{clean_mobile}",
                    "type": "template",
                    "template": {
                        "name": tpl,
                        "language": {"code": os.environ.get('WHATSAPP_TEMPLATE_LANG', 'en')},
                        "components": [{"type": "body", "parameters": [{"type": "text", "text": message_text[:500]}]}]
                    }
                }
            else:
                body_obj = {
                    "messaging_product": "whatsapp",
                    "to": f"91{clean_mobile}",
                    "type": "text",
                    "text": {"body": message_text[:1000]}
                }
            req = urllib.request.Request(
                url,
                data=json.dumps(body_obj).encode('utf-8'),
                headers={"Authorization": f"Bearer {wa_token}", "Content-Type": "application/json"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                res_body = json.loads(resp.read().decode('utf-8'))
                return {"delivered": True, "status": "sent", "provider": "Meta WhatsApp Cloud", "response": res_body, "retryable": False}
        except urllib.error.HTTPError as e:
            return {"delivered": False, "status": "failed", "provider": "Meta WhatsApp Cloud", "error": f"HTTP {e.code}", "retryable": e.code >= 500 or e.code == 429}
        except Exception as e:
            return {"delivered": False, "status": "failed", "provider": "Meta WhatsApp Cloud", "error": str(e), "retryable": True}

    # 2. Twilio WhatsApp API
    sid = os.environ.get('TWILIO_ACCOUNT_SID', '').strip()
    token = os.environ.get('TWILIO_AUTH_TOKEN', '').strip()
    wa_from = os.environ.get('TWILIO_WHATSAPP_NUMBER', '').strip()
    if sid and token and wa_from:
        try:
            url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
            sender = wa_from if wa_from.startswith('whatsapp:') else f"whatsapp:{wa_from}"
            post_data = urllib.parse.urlencode({"To": f"whatsapp:+91{clean_mobile}", "From": sender, "Body": message_text[:1000]}).encode('utf-8')
            b64_auth = base64.b64encode(f"{sid}:{token}".encode('ascii')).decode('ascii')
            req = urllib.request.Request(url, data=post_data, headers={"Authorization": f"Basic {b64_auth}"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                res_body = json.loads(resp.read().decode('utf-8'))
                return {"delivered": True, "status": "sent", "provider": "Twilio WhatsApp", "messageId": res_body.get('sid'), "retryable": False}
        except urllib.error.HTTPError as e:
            return {"delivered": False, "status": "failed", "provider": "Twilio WhatsApp", "error": f"HTTP {e.code}", "retryable": e.code >= 500 or e.code == 429}
        except Exception as e:
            return {"delivered": False, "status": "failed", "provider": "Twilio WhatsApp", "error": str(e), "retryable": True}

    return {"delivered": False, "status": "skipped_unconfigured", "provider": "none", "error": "No approved WhatsApp provider credentials configured.", "retryable": False}


def dispatch_external_notification(channel: str, mobile: str, title: str, message: str, user_consented: bool = False, max_retries: int = 2) -> dict:
    """Dispatches an external SMS or WhatsApp alert with bounded retry on transient failures."""
    text = f"Labour Link - {title}: {message}"
    attempts = 0
    last_res = {"delivered": False, "status": "failed", "provider": "none", "error": "Unsupported channel", "retryable": False}
    while attempts <= max_retries:
        attempts += 1
        if channel == 'whatsapp':
            last_res = send_real_whatsapp_message(mobile, text, user_consented=user_consented)
        elif channel == 'sms':
            last_res = send_real_sms_message(mobile, text, user_consented=user_consented)
        else:
            break
        if last_res.get('delivered') or not last_res.get('retryable'):
            break
    last_res['attempts'] = attempts
    return last_res


def send_email_notification(to_email: str, subject: str, text_body: str, html_body: str = None) -> dict:
    """Sends a transactional email notification via configured Brevo API or SMTP credentials without ever faking delivery."""
    load_env()
    status = get_notification_provider_status()
    if not status.get('email_enabled'):
        return {"delivered": False, "provider": "none", "error": "Email notifications are disabled (EMAIL_NOTIFICATIONS_ENABLED=false)."}
    clean_to = str(to_email or '').strip()
    if '@' not in clean_to:
        return {"delivered": False, "provider": "none", "error": "Valid recipient email address is required."}

    brevo_key = os.environ.get('BREVO_API_KEY', '').strip()
    brevo_sender = os.environ.get('BREVO_SENDER_EMAIL', '').strip()
    if brevo_key and not brevo_key.startswith('your_brevo') and brevo_sender:
        try:
            payload = {
                "sender": {"name": "Labour Link", "email": brevo_sender},
                "to": [{"email": clean_to}],
                "subject": str(subject or 'Labour Link Notification')[:160],
                "textContent": str(text_body or ''),
            }
            if html_body:
                payload["htmlContent"] = html_body
            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=json.dumps(payload).encode('utf-8'),
                headers={"accept": "application/json", "api-key": brevo_key, "content-type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
                return {"delivered": True, "provider": "Brevo Email"}
        except urllib.error.HTTPError as he:
            return {"delivered": False, "provider": "Brevo Email", "error": f"HTTP {he.code}"}
        except Exception as exc:
            return {"delivered": False, "provider": "Brevo Email", "error": str(exc)}

    smtp_host = os.environ.get('SMTP_HOST', '').strip()
    smtp_port = int(os.environ.get('SMTP_PORT', '587') or '587')
    smtp_user = os.environ.get('SMTP_USER', '').strip()
    smtp_pass = os.environ.get('SMTP_PASS', '').strip()
    smtp_from = (os.environ.get('SMTP_FROM_EMAIL') or smtp_user).strip()
    use_ssl = os.environ.get('SMTP_USE_SSL', '').strip().lower() in ('1', 'true', 'yes') or smtp_port == 465
    if smtp_host and smtp_user and smtp_pass and smtp_from:
        msg = EmailMessage()
        msg['Subject'] = str(subject or 'Labour Link Notification')[:160]
        msg['From'] = smtp_from
        msg['To'] = clean_to
        msg.set_content(str(text_body or ''))
        if html_body:
            msg.add_alternative(html_body, subtype='html')
        try:
            if use_ssl:
                with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=10) as srv:
                    srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            else:
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as srv:
                    srv.ehlo()
                    if os.environ.get('SMTP_USE_TLS', 'true').strip().lower() not in ('0', 'false', 'no'):
                        srv.starttls()
                        srv.ehlo()
                    srv.login(smtp_user, smtp_pass)
                    srv.send_message(msg)
            return {"delivered": True, "provider": "SMTP"}
        except Exception as exc:
            return {"delivered": False, "provider": "SMTP", "error": f"{type(exc).__name__}"}

    return {"delivered": False, "provider": "none", "error": "Email notification credentials are not configured on this server."}

