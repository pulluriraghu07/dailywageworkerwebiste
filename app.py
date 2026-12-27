import os
import random
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
import database
import sms_service

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, static_folder=None, template_folder=None)
CORS(app)

# Ensure database schema and seed data exist on startup
try:
    database.init_db()
    db_status = database.get_db_info()
    print(f"DailyWork DB connected: {db_status['engine']} (persistent={db_status['persistent']})")
except Exception as startup_err:
    print(f"CRITICAL Database startup error: {startup_err}")


@app.route('/')
def index():
    candidates = [
        os.path.join(BASE_DIR, 'templates', 'index.html'),
        os.path.join(BASE_DIR, 'index.html')
    ]
    for path in candidates:
        if os.path.isfile(path):
            with open(path, 'r', encoding='utf-8') as f:
                return f.read(), 200, {'Content-Type': 'text/html; charset=utf-8'}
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


# --- HEALTH & DIAGNOSTICS ---

@app.route('/api/health', methods=['GET'])
def health_check():
    db_info = database.get_db_info()
    stats = database.get_dashboard_stats() if db_info.get('connected') else {}
    return jsonify({
        'status': 'ok' if db_info.get('connected') else 'degraded',
        'database': db_info,
        'stats': stats
    }), 200 if db_info.get('connected') else 500


# --- AUTHENTICATION ROUTES ---

@app.route('/api/auth/send-otp', methods=['POST'])
def send_otp():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    if not mobile or len(mobile) < 10:
        return jsonify({'error': 'Please enter a valid 10-digit mobile number'}), 400

    email = str(data.get('email', '')).strip() or None

    otp = str(random.randint(100000, 999999))
    database.save_otp(mobile, otp)

    # Trigger real SMS/Email via configured provider (Brevo, Fast2SMS, 2Factor, Twilio)
    sms_result = sms_service.send_real_otp(mobile, otp, email=email)

    return jsonify({
        'success': True,
        'mobile': mobile,
        'otp': otp,
        'real_sms_sent': sms_result.get('delivered', False),
        'provider': sms_result.get('provider', 'demo_simulator'),
        'sms_status': sms_result.get('message') or sms_result.get('error'),
        'expires_in_seconds': 600,
        'message': f"OTP sent to +91 {mobile}"
    })


@app.route('/api/auth/verify-otp', methods=['POST'])
def verify_otp_endpoint():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    otp = str(data.get('otp', '')).strip()

    if not database.verify_otp(mobile, otp):
        return jsonify({'error': 'Invalid or expired OTP. Please check and try again.'}), 400

    worker = database.get_worker_by_mobile(mobile)
    admin = database.get_admin_by_mobile(mobile)

    return jsonify({
        'success': True,
        'mobile': mobile,
        'is_registered_worker': bool(worker),
        'worker': worker,
        'is_registered_admin': bool(admin),
        'admin': {k: v for k, v in admin.items() if k != 'password_hash'} if admin else None
    })


@app.route('/api/auth/admin/register', methods=['POST'])
def admin_register():
    data = request.get_json() or {}
    name = data.get('name', '').strip()
    mobile = database.normalize_mobile(data.get('mobile', ''))
    password = data.get('password', '').strip()
    company = data.get('company', '').strip()
    gst = data.get('gst', '').strip()
    region = data.get('region', '').strip()

    if not name or not mobile or len(mobile) < 10 or not password:
        return jsonify({'error': 'Name, valid 10-digit mobile number, and password are required'}), 400

    admin = database.create_admin(name, mobile, password, company, gst, region)
    return jsonify({
        'success': True,
        'admin': {k: v for k, v in admin.items() if k != 'password_hash'}
    })


@app.route('/api/auth/admin/login', methods=['POST'])
def admin_login():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    password = data.get('password', '').strip()
    otp = data.get('otp', '').strip()

    admin = database.get_admin_by_mobile(mobile)
    if not admin:
        return jsonify({'error': 'No admin account found for this mobile. Please sign up first.'}), 404

    if password:
        if database.hash_password(password) != admin['password_hash']:
            return jsonify({'error': 'Incorrect password'}), 401
    elif otp:
        if not database.verify_otp(mobile, otp):
            return jsonify({'error': 'Invalid or expired OTP'}), 400
    else:
        return jsonify({'error': 'Either password or OTP is required to log in'}), 400

    return jsonify({
        'success': True,
        'admin': {k: v for k, v in admin.items() if k != 'password_hash'}
    })


@app.route('/api/admin/profile', methods=['PUT'])
def update_admin_profile_endpoint():
    data = request.get_json() or {}
    mobile = database.normalize_mobile(data.get('mobile', ''))
    if not mobile or len(mobile) < 10:
        return jsonify({'error': 'Admin mobile number is required'}), 400

    updated = database.update_admin_profile(mobile, data)
    if not updated:
        return jsonify({'error': 'Admin account not found'}), 404

    return jsonify({
        'success': True,
        'admin': {k: v for k, v in updated.items() if k != 'password_hash'}
    })


@app.route('/api/admin/broadcast', methods=['POST'])
def admin_broadcast():
    data = request.get_json() or {}
    title = data.get('title', 'Site Shift Reminder').strip()
    message = data.get('message', 'Please report to the work site 15 minutes before shift start.').strip()
    database.create_notification('worker', 'all', title, message, notif_type='job_posted')
    confirmed_workers = database.get_workers(status='Confirmed')
    return jsonify({
        'success': True,
        'recipients_count': len(confirmed_workers),
        'message': f"Broadcast alert sent to {len(confirmed_workers)} confirmed workers!"
    })


# --- WORKERS (USER PORTAL) ROUTES ---

@app.route('/api/workers', methods=['GET'])
def list_workers():
    query = request.args.get('q', '').strip()
    trade = request.args.get('trade', '').strip()
    status = request.args.get('status', '').strip()
    workers = database.get_workers(query=query or None, trade=trade or None, status=status or None)
    return jsonify(workers)


@app.route('/api/workers/<worker_id>', methods=['GET'])
def get_worker(worker_id):
    match = database.get_worker_by_id(worker_id)
    if not match:
        return jsonify({'error': 'Worker not found'}), 404
    return jsonify(match)


@app.route('/api/workers', methods=['POST'])
def register_worker():
    data = request.get_json() or {}
    if not data.get('name') or not data.get('mobile'):
        return jsonify({'error': 'Full name and mobile number are required'}), 400

    saved_worker = database.create_worker(data)
    return jsonify({
        'success': True,
        'message': 'Worker registered successfully!',
        'worker': saved_worker
    }), 201


@app.route('/api/workers/<worker_id>', methods=['PUT', 'PATCH'])
def update_worker_endpoint(worker_id):
    data = request.get_json() or {}
    updated = database.update_worker(worker_id, data)
    if not updated:
        return jsonify({'error': 'Worker not found'}), 404
    return jsonify({'success': True, 'worker': updated})


@app.route('/api/workers/<worker_id>/confirm', methods=['POST'])
def confirm_worker_direct_endpoint(worker_id):
    res = database.confirm_worker_direct(worker_id)
    return jsonify(res)


@app.route('/api/workers/<worker_id>/applications', methods=['GET'])
def list_worker_applications(worker_id):
    apps = database.get_worker_applications(worker_id)
    return jsonify(apps)


# --- JOBS ROUTES ---

@app.route('/api/jobs', methods=['GET'])
def list_jobs():
    status = request.args.get('status', '').strip()
    jobs = database.get_jobs(status=status or None)
    return jsonify(jobs)


@app.route('/api/jobs/<job_id>', methods=['GET'])
def get_job(job_id):
    jobs = database.get_jobs()
    match = next((j for j in jobs if j['id'] == job_id), None)
    if not match:
        return jsonify({'error': 'Job not found'}), 404
    match['workers'] = database.get_job_workers(job_id)
    return jsonify(match)


@app.route('/api/jobs', methods=['POST'])
def post_job():
    data = request.get_json() or {}
    if not data.get('work_type') or not data.get('site_address'):
        return jsonify({'error': 'Work type and site address are required'}), 400

    new_job = database.create_job(data)
    is_duplicate = bool(new_job.pop('duplicate', False))
    return jsonify({
        'success': True,
        'duplicate': is_duplicate,
        'message': 'Job already exists (duplicate prevented).' if is_duplicate else 'Job posted successfully!',
        'job': new_job
    }), 200 if is_duplicate else 201


@app.route('/api/jobs/<job_id>', methods=['PUT', 'PATCH'])
def update_job_endpoint(job_id):
    data = request.get_json() or {}
    updated = database.update_job(job_id, data)
    if not updated:
        return jsonify({'error': 'Job not found'}), 404
    return jsonify({'success': True, 'job': updated})


@app.route('/api/jobs/<job_id>', methods=['DELETE'])
def delete_job_endpoint(job_id):
    database.delete_job(job_id)
    return jsonify({'success': True, 'deleted_id': job_id})


@app.route('/api/jobs/<job_id>/apply', methods=['POST'])
def apply_job(job_id):
    data = request.get_json() or {}
    worker_id = data.get('worker_id')
    if not worker_id:
        return jsonify({'error': 'worker_id is required'}), 400

    res = database.apply_for_job(job_id, worker_id)
    return jsonify(res)


@app.route('/api/jobs/<job_id>/workers/<worker_id>/confirm', methods=['POST'])
def confirm_worker_endpoint(job_id, worker_id):
    res = database.confirm_worker(job_id, worker_id)
    return jsonify(res)


# --- NOTIFICATIONS ROUTES ---

@app.route('/api/notifications', methods=['GET'])
def list_notifications():
    recipient_type = request.args.get('type', 'admin')
    since_id = int(request.args.get('since', 0))
    notifs = database.get_notifications(recipient_type=recipient_type, since_id=since_id)
    return jsonify(notifs)


@app.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
def read_notification(notif_id):
    database.mark_notification_read(notif_id)
    return jsonify({'success': True})


# --- STATS ROUTE ---

@app.route('/api/stats', methods=['GET'])
def get_stats():
    stats = database.get_dashboard_stats()
    return jsonify(stats)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f"DailyWork server running on http://127.0.0.1:{port}")
    app.run(host='0.0.0.0', port=port, debug=False)
