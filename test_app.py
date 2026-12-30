import hashlib
import os
import sqlite3
import sys
import tempfile

# Isolated SQLite test DB & Private Uploads Dir
_tmp_dir = tempfile.mkdtemp(prefix='labourlink_sec_test_')
os.environ['SQLITE_DB_PATH'] = os.path.join(_tmp_dir, 'test_labourlink_sec.db')
os.environ['PRIVATE_UPLOAD_DIR'] = os.path.join(_tmp_dir, 'priv_docs')
os.environ.pop('DATABASE_URL', None)
os.environ.pop('SEED_DEMO_DATA', None)
os.environ['SECRET_KEY'] = 'test_only_signing_secret_key_for_ci_verification_999'

import io
import shutil
import database
import sms_service
import app as app_module
from app import app

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')


def run_legacy_migration_test():
    """Verify v1->v5 migration preserves legacy worker/admin/job records and upgrades safely."""
    legacy_db_path = os.path.join(_tmp_dir, 'legacy_v1.db')
    orig_path = os.environ['SQLITE_DB_PATH']
    try:
        conn = sqlite3.connect(legacy_db_path)
        legacy_sha = hashlib.sha256(b'LegacyPass9').hexdigest()
        conn.executescript(f'''
            CREATE TABLE workers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                age INTEGER,
                gender TEXT,
                mobile TEXT UNIQUE NOT NULL,
                primary_category TEXT NOT NULL,
                skills TEXT,
                experience TEXT,
                wage TEXT,
                available_days TEXT,
                shift TEXT,
                address TEXT,
                pincode TEXT,
                travel TEXT,
                gov_id TEXT,
                status TEXT DEFAULT 'Pending',
                created_at TEXT
            );
            CREATE TABLE admins (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                mobile TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                company TEXT,
                gst TEXT,
                region TEXT,
                created_at TEXT
            );
            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                work_type TEXT NOT NULL,
                icon TEXT,
                worker_count INTEGER DEFAULT 1,
                skill_level TEXT,
                work_date TEXT,
                start_time TEXT,
                duration TEXT,
                daily_wage TEXT,
                description TEXT,
                special_req TEXT,
                site_address TEXT,
                pincode TEXT,
                landmark TEXT,
                district TEXT,
                radius TEXT DEFAULT '10 km',
                status TEXT DEFAULT 'open',
                admin_mobile TEXT,
                created_at TEXT
            );
            CREATE TABLE applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id TEXT NOT NULL,
                worker_id TEXT NOT NULL,
                distance TEXT,
                status TEXT DEFAULT 'Pending',
                applied_at TEXT
            );
            CREATE TABLE notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recipient_type TEXT NOT NULL,
                recipient_id TEXT,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                type TEXT,
                is_read INTEGER DEFAULT 0,
                created_at TEXT
            );
            CREATE TABLE otps (
                mobile TEXT PRIMARY KEY,
                otp TEXT NOT NULL,
                created_at TEXT
            );

            INSERT INTO admins (id, name, mobile, password_hash, company, region, created_at)
            VALUES ('ADM-LEGACY', 'Legacy Contractor', '9111122222', '{legacy_sha}', 'Legacy Builders', 'Hyderabad', '2026-01-01 10:00:00');

            INSERT INTO workers (id, name, mobile, primary_category, wage, status, created_at)
            VALUES ('WRK-LEGACY', 'Existing Mason', '9222233333', 'Masonry & Tiling', '₹600', 'Confirmed', '2026-01-01 10:05:00');

            INSERT INTO jobs (id, work_type, worker_count, work_date, start_time, daily_wage, site_address, admin_mobile, status, created_at)
            VALUES ('JOB-LEGACY', 'Masonry & Tiling', 2, '2026-12-30', '8:00 AM', '650', 'Madhapur', '9111122222', 'open', '2026-01-01 10:10:00');
        ''')
        conn.commit()
        conn.close()

        os.environ['SQLITE_DB_PATH'] = legacy_db_path
        database.init_db()

        workers = database.get_workers()
        assert len(workers) == 1 and workers[0]['id'] == 'WRK-LEGACY'
        employer = database.get_employer_by_mobile('9111122222')
        assert employer is not None and employer['id'] == 'ADM-LEGACY'
        jobs = database.get_jobs()
        assert len(jobs) == 1 and jobs[0]['employer_id'] == 'ADM-LEGACY'

        # Verify legacy SHA-256 user logs in once and gets upgraded transparently to Argon2id
        auth_res = database.authenticate_employer('9111122222', 'LegacyPass9')
        assert auth_res['success'] is True
        upgraded = database.get_employer_by_mobile('9111122222')
        assert upgraded['password_hash'].startswith('$argon2id$'), "Legacy SHA-256 hash should auto-upgrade to Argon2id"

        with database.db_transaction() as (_, cur):
            cur.execute('SELECT version FROM schema_migrations ORDER BY version')
            versions = [r['version'] for r in cur.fetchall()]
            assert versions == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11], f"Expected [1..11], got {versions}"

        print("✓ Legacy v1->v11 migration preservation, employer backfill & Argon2id upgrade passed")
    finally:
        os.environ['SQLITE_DB_PATH'] = orig_path


def run_tests():
    captured_sms = {}
    orig_send_real_otp = sms_service.send_real_otp

    def _mock_sms_capture(mobile, otp, email=None):
        clean = database.normalize_mobile(mobile)
        captured_sms[clean] = otp
        return {'delivered': True, 'provider': 'MockSMSGateway', 'message': f'Dispatched to {clean}'}

    sms_service.send_real_otp = _mock_sms_capture

    try:
        print("Initializing clean DB (no dummy seed data)...")
        database.init_db()
        db_info = database.get_db_info()
        assert db_info['connected'] is True and db_info['schema_version'] == 11
        print(f"✓ DB Engine: {db_info['engine']} (schema_version={db_info['schema_version']})")

        # 1. Argon2id hashing & password strength checks
        pwd_hash = database.hash_password('StrongPass99')
        assert pwd_hash.startswith('$argon2id$'), f"Expected Argon2id hash, got {pwd_hash}"
        ok, _ = database.verify_password('StrongPass99', pwd_hash)
        assert ok is True
        bad_ok, _ = database.verify_password('WrongPass99', pwd_hash)
        assert bad_ok is False
        assert database.validate_password_strength('12345')[0] is False
        assert database.validate_password_strength('password')[0] is False
        assert database.validate_password_strength('abcdefgh')[0] is False
        assert database.validate_password_strength('StrongPass99')[0] is True
        print("✓ Argon2id hashing & password strength validation passed")

        # 2. OTP security: NO 123456 bypass, hashed DB storage, expiry, max 5 attempts, single-use
        otp_code = database.generate_secure_otp()
        database.save_otp('+91 99999 88888', otp_code, purpose='auth', expiry_seconds=600)
        assert database.verify_otp('9999988888', '123456') is False, "Universal 123456 bypass MUST be removed"
        with database.db_transaction() as (_, cur):
            cur.execute('SELECT otp, otp_hash FROM otps WHERE mobile = ?', ('9999988888',))
            otp_row = cur.fetchone()
            assert otp_row['otp'] == '******' and otp_row['otp_hash'] != otp_code

        assert database.verify_otp('9999988888', otp_code, purpose='auth', consume=True) is True
        assert database.verify_otp('9999988888', otp_code, purpose='auth', consume=True) is False, "OTP must be single-use"

        # Max attempts (5 wrong tries locks OTP)
        otp_lock_test = database.generate_secure_otp()
        database.save_otp('9999988881', otp_lock_test, purpose='auth', expiry_seconds=600)
        for _ in range(5):
            assert database.verify_otp('9999988881', '000000') is False
        assert database.verify_otp_detailed('9999988881', otp_lock_test)['valid'] is False, "OTP must lock after 5 wrong guesses"

        # Expired OTP rejection
        otp_exp_code = database.generate_secure_otp()
        database.save_otp('9999988882', otp_exp_code, purpose='auth', expiry_seconds=-5)
        assert database.verify_otp_detailed('9999988882', otp_exp_code)['reason'] == 'expired'
        print("✓ OTP security (no bypass, hashed, single-use, expiry, max attempts) passed")

        client = app.test_client()

        # 3. Unauthenticated access blocked & security headers + CORS restriction verified
        assert client.get('/api/workers').status_code == 401
        assert client.post('/api/jobs', json={'work_type': 'Plumbing', 'site_address': 'Hyd'}).status_code == 401
        assert client.get('/api/notifications').status_code == 401
        assert client.get('/api/complaints').status_code == 401

        home_resp = client.get('/')
        assert home_resp.status_code == 200
        assert home_resp.headers.get('X-Frame-Options') == 'DENY'
        assert home_resp.headers.get('X-Content-Type-Options') == 'nosniff'
        assert 'Content-Security-Policy' in home_resp.headers

        bad_cors = client.get('/api/health', headers={'Origin': 'https://evil-attacker.example'})
        assert bad_cors.headers.get('Access-Control-Allow-Origin') != '*'
        assert bad_cors.headers.get('Access-Control-Allow-Origin') != 'https://evil-attacker.example'

        good_cors = client.get('/api/health', headers={'Origin': 'http://127.0.0.1:5000'})
        assert good_cors.headers.get('Access-Control-Allow-Origin') == 'http://127.0.0.1:5000'
        print("✓ Public endpoint locks, security headers & CORS allowlist verified")

        # 4. API Send OTP never exposes OTP + rate limits repeated requests
        csrf_resp = client.get('/api/auth/csrf-token')
        csrf_tok = csrf_resp.get_json()['csrf_token']

        # Missing CSRF with cookie must return 403
        no_csrf = client.post('/api/auth/send-otp', json={'mobile': '9888877777'})
        assert no_csrf.status_code == 403, "Cookie request without X-CSRF-Token must fail with 403"

        send_resp1 = client.post('/api/auth/send-otp', json={'mobile': '9888877777'}, headers={'X-CSRF-Token': csrf_tok})
        assert send_resp1.status_code == 200
        assert 'otp' not in send_resp1.get_json(), "API response MUST NEVER expose OTP"
        worker1_otp = captured_sms['9888877777']

        # Trigger OTP send rate limit (>3 within 5 min)
        assert client.post('/api/auth/send-otp', json={'mobile': '9888877777'}, headers={'X-CSRF-Token': csrf_tok}).status_code == 200
        assert client.post('/api/auth/send-otp', json={'mobile': '9888877777'}, headers={'X-CSRF-Token': csrf_tok}).status_code == 200
        rate_resp = client.post('/api/auth/send-otp', json={'mobile': '9888877777'}, headers={'X-CSRF-Token': csrf_tok})
        assert rate_resp.status_code == 429
        latest_w1_otp = captured_sms['9888877777']

        # 5. Worker A OTP verification -> session + Aadhaar masking + cannot spoof phone or view Worker B
        v_w1 = client.post('/api/auth/verify-otp', json={'mobile': '9888877777', 'otp': latest_w1_otp, 'role': 'worker'}, headers={'X-CSRF-Token': csrf_tok})
        assert v_w1.status_code == 200
        w1_token = v_w1.get_json()['token']
        w1_headers = {'Authorization': f'Bearer {w1_token}'}

        # Clear cookies on a fresh client to test clean Bearer multi-user sessions
        c_w1 = app.test_client()
        spoof_reg = c_w1.post('/api/workers', json={'name': 'Spoofer', 'mobile': '9777766666'}, headers=w1_headers)
        assert spoof_reg.status_code == 403, "Worker cannot register another person's mobile number"

        reg_w1 = c_w1.post('/api/workers', json={
            'name': 'Kavitha Reddy',
            'mobile': '9888877777',
            'primary_category': 'Painting & Whitewashing',
            'wage': '₹550',
            'aadhar': '123456789012',
            'address': 'Flat 202, KPHB, Hyderabad',
            'emergency_contact': '9000090000'
        }, headers=w1_headers)
        assert reg_w1.status_code == 201
        w1 = reg_w1.get_json()['worker']
        assert 'aadhar' not in w1 and w1['aadhar_masked'] == 'XXXX-XXXX-9012', "Plaintext Aadhaar must never be exposed"

        # Worker B registers separately
        c_w2 = app.test_client()
        c_w2.get('/api/auth/csrf-token')
        c_w2_csrf = c_w2.get('/api/auth/csrf-token').get_json()['csrf_token']
        c_w2.post('/api/auth/send-otp', json={'mobile': '9777766666'}, headers={'X-CSRF-Token': c_w2_csrf})
        v_w2 = c_w2.post('/api/auth/verify-otp', json={'mobile': '9777766666', 'otp': captured_sms['9777766666'], 'role': 'worker'}, headers={'X-CSRF-Token': c_w2_csrf})
        w2_headers = {'Authorization': f"Bearer {v_w2.get_json()['token']}"}
        w2 = c_w2.post('/api/workers', json={
            'name': 'Manoj Kumar',
            'mobile': '9777766666',
            'primary_category': 'Plumbing',
            'address': 'House 19, Miyapur, Hyderabad',
            'emergency_contact': '9111191111'
        }, headers=w2_headers).get_json()['worker']

        # Worker A cannot access Worker B profile or applications or list workers
        assert c_w1.get(f"/api/workers/{w2['id']}", headers=w1_headers).status_code == 403
        assert c_w1.put(f"/api/workers/{w2['id']}", json={'name': 'Hacked'}, headers=w1_headers).status_code == 403
        assert c_w1.get(f"/api/workers/{w2['id']}/applications", headers=w1_headers).status_code == 403
        assert c_w1.get('/api/workers', headers=w1_headers).status_code == 403
        print("✓ Worker OTP session, Aadhaar masking & cross-worker RBAC isolation passed")

        # 6. Employer OTP-verified registration, strong password enforcement, 5-attempt lockout & password reset
        c_emp1 = app.test_client()
        e1_csrf = c_emp1.get('/api/auth/csrf-token').get_json()['csrf_token']
        # Attempt registration without verified OTP must fail (403)
        unverified_reg = c_emp1.post('/api/auth/admin/register', json={
            'name': 'Ramesh', 'mobile': '9876543210', 'password': 'StrongEmpPassword1'
        }, headers={'X-CSRF-Token': e1_csrf})
        assert unverified_reg.status_code == 403

        c_emp1.post('/api/auth/send-otp', json={'mobile': '9876543210', 'purpose': 'employer_signup'}, headers={'X-CSRF-Token': e1_csrf})
        v_e1 = c_emp1.post('/api/auth/verify-otp', json={
            'mobile': '9876543210', 'otp': captured_sms['9876543210'], 'role': 'employer', 'purpose': 'employer_signup'
        }, headers={'X-CSRF-Token': e1_csrf})
        e1_onboard_tok = v_e1.get_json()['token']

        # Weak password rejected
        weak_reg = c_emp1.post('/api/auth/admin/register', json={
            'name': 'Ramesh', 'mobile': '9876543210', 'password': 'weak'
        }, headers={'Authorization': f'Bearer {e1_onboard_tok}'})
        assert weak_reg.status_code == 400

        reg_e1 = c_emp1.post('/api/auth/admin/register', json={
            'name': 'Ramesh Contractor', 'mobile': '9876543210', 'password': 'EmpPassword1', 'company': 'Ramesh Builders'
        }, headers={'Authorization': f'Bearer {e1_onboard_tok}'})
        assert reg_e1.status_code == 200
        emp1_data = reg_e1.get_json()['admin']
        assert 'password_hash' not in emp1_data
        emp1_headers = {'Authorization': f"Bearer {reg_e1.get_json()['token']}"}

        # Onboarding token is revoked once employer account is created
        c_emp1_dup = app.test_client()
        assert c_emp1_dup.post('/api/auth/admin/register', json={
            'name': 'Attacker', 'mobile': '9876543210', 'password': 'EmpPassword99'
        }, headers={'Authorization': f'Bearer {e1_onboard_tok}'}).status_code == 403

        # Duplicate registration attempt for already-registered mobile rejected with 409 (prevents account takeover)
        dup_reg = c_emp1_dup.post('/api/auth/admin/register', json={
            'name': 'Attacker', 'mobile': '9876543210', 'password': 'EmpPassword99'
        }, headers=emp1_headers)
        assert dup_reg.status_code == 409

        # Brute-force login lockout (5 failures -> 423)
        c_brute = app.test_client()
        for idx in range(5):
            r_fail = c_brute.post('/api/auth/admin/login', json={'mobile': '9876543210', 'password': 'WrongPassword1'})
            assert r_fail.status_code == (423 if idx == 4 else 401)
        assert c_brute.post('/api/auth/admin/login', json={'mobile': '9876543210', 'password': 'EmpPassword1'}).status_code == 423

        # Password reset via OTP unlocks account & revokes old sessions
        c_brute.post('/api/auth/forgot-password/request', json={'mobile': '9876543210', 'role': 'employer'})
        reset_otp = captured_sms['9876543210']
        reset_ok = c_brute.post('/api/auth/forgot-password/reset', json={
            'mobile': '9876543210', 'otp': reset_otp, 'new_password': 'NewEmpPassword2', 'role': 'employer'
        })
        assert reset_ok.status_code == 200
        assert c_emp1.get('/api/auth/session', headers=emp1_headers).get_json()['authenticated'] is False, "Password reset must revoke old sessions"

        login_e1 = c_brute.post('/api/auth/admin/login', json={'mobile': '9876543210', 'password': 'NewEmpPassword2'})
        assert login_e1.status_code == 200
        emp1_headers = {'Authorization': f"Bearer {login_e1.get_json()['token']}"}
        print("✓ Employer signup OTP proof, takeover protection, brute-force lockout & password reset passed")

        # 7. Privacy & Multi-Employer Isolation (Jobs, Applications, Wages, Payments, SQLi)
        job_e1 = c_emp1.post('/api/jobs', json={
            'work_type': 'Plumbing', 'worker_count': 2, 'site_address': 'Kondapur, Hyd', 'district': 'Hyderabad',
            'work_date': '2026-12-29', 'start_time': '8:00 AM', 'daily_wage': '600', 'admin_mobile': '9876543210'
        }, headers=emp1_headers).get_json()['job']

        # Public jobs strip admin_mobile & employer_id
        pub_jobs = app.test_client().get('/api/jobs').get_json()
        assert 'admin_mobile' not in pub_jobs[0] and 'employer_id' not in pub_jobs[0]

        # Employer 1 queries /api/workers BEFORE Worker 1 applies -> mobile & home street masked, NO emergency contact/aadhar
        unlinked_list = c_emp1.get('/api/workers', headers=emp1_headers).get_json()
        u_w1 = next(x for x in unlinked_list if x['id'] == w1['id'])
        assert u_w1['mobile'] == '******7777' and u_w1.get('mobile_masked') is True
        assert 'aadhar' not in u_w1 and 'emergency_contact' not in u_w1

        # SQL injection check on worker search
        sqli_resp = c_emp1.get("/api/workers?q=' OR 1=1 --", headers=emp1_headers)
        assert sqli_resp.status_code == 200 and len(sqli_resp.get_json()) == 0

        # Worker 1 cannot apply on behalf of Worker 2
        assert c_w1.post(f"/api/jobs/{job_e1['id']}/apply", json={'worker_id': w2['id']}, headers=w1_headers).status_code == 403
        # Worker 1 applies for themselves -> MUST be initial status 'Applied' (never Confirmed/Accepted automatically)
        app_w1_resp = c_w1.post(f"/api/jobs/{job_e1['id']}/apply", json={'worker_id': w1['id']}, headers=w1_headers)
        assert app_w1_resp.status_code == 200
        app_w1_json = app_w1_resp.get_json()
        assert app_w1_json['already_applied'] is False and app_w1_json['status'] == 'Applied'
        app_w1_id = app_w1_json['application_id']

        # Duplicate application prevented cleanly
        dup_app_resp = c_w1.post(f"/api/jobs/{job_e1['id']}/apply", json={'worker_id': w1['id']}, headers=w1_headers)
        assert dup_app_resp.status_code == 200 and dup_app_resp.get_json()['already_applied'] is True

        # Now Employer 1 can contact Worker 1 (linked to Employer 1's job), while Worker 2 stays masked!
        linked_list = c_emp1.get('/api/workers', headers=emp1_headers).get_json()
        l_w1 = next(x for x in linked_list if x['id'] == w1['id'])
        l_w2 = next(x for x in linked_list if x['id'] == w2['id'])
        assert l_w1['mobile'] == '9888877777'
        assert l_w2['mobile'] == '******6666'
        assert 'aadhar' not in l_w1 and 'emergency_contact' not in l_w1

        # Register Employer 2 & verify Employer 2 cannot alter Employer 1's job, confirm workers on it, or access Worker 1 directly
        c_emp2 = app.test_client()
        e2_csrf = c_emp2.get('/api/auth/csrf-token').get_json()['csrf_token']
        c_emp2.post('/api/auth/send-otp', json={'mobile': '9888811111', 'purpose': 'employer_signup'}, headers={'X-CSRF-Token': e2_csrf})
        e2_reg = c_emp2.post('/api/auth/admin/register', json={
            'name': 'Second Emp', 'mobile': '9888811111', 'password': 'EmpTwoPassword1', 'otp': captured_sms['9888811111']
        }, headers={'X-CSRF-Token': e2_csrf})
        emp2_data = e2_reg.get_json()['admin']
        emp2_headers = {'Authorization': f"Bearer {e2_reg.get_json()['token']}"}

        assert c_emp2.put(f"/api/jobs/{job_e1['id']}", json={'status': 'closed'}, headers=emp2_headers).status_code == 403
        assert c_emp2.delete(f"/api/jobs/{job_e1['id']}", headers=emp2_headers).status_code == 403
        assert c_emp2.post(f"/api/jobs/{job_e1['id']}/workers/{w1['id']}/confirm", headers=emp2_headers).status_code == 403
        assert c_emp2.post(f"/api/applications/{app_w1_id}/decision", json={'status': 'Accepted'}, headers=emp2_headers).status_code == 403
        assert c_emp2.get(f"/api/workers/{w1['id']}", headers=emp2_headers).status_code == 403
        print("✓ Employer multi-tenant isolation, SQLi resistance & progressive PII privacy passed")

        # 8. Full Employment Marketplace Lifecycle (Worker Edit, Job Search/Filters, Application Workflow, Capacity Limit, Completion & History)
        edit_w1 = c_w1.put(f"/api/workers/{w1['id']}", json={
            'skills': ['Painting', 'Waterproofing'],
            'experience': '5–10 years',
            'wage': '₹700',
            'start_time': '7:00 AM',
            'end_time': '4:00 PM',
            'availability_status': 'Busy'
        }, headers=w1_headers)
        assert edit_w1.status_code == 200
        assert edit_w1.get_json()['worker']['availability_status'] == 'Busy'
        assert 'Waterproofing' in edit_w1.get_json()['worker']['skills']

        # Employer 1 creates a 1-slot job with all 10 marketplace fields
        mkt_job_resp = c_emp1.post('/api/jobs', json={
            'job_title': 'Lead Wall Painter Needed',
            'work_type': 'Painting & Whitewashing',
            'job_desc': 'Interior exterior putty and primer work',
            'required_skills': ['Painting', 'Wall Putty'],
            'worker_count': 1,
            'daily_wage': '750',
            'site_address': 'Plot 14, Madhapur',
            'district': 'Hyderabad – Gachibowli',
            'work_date': '2026-12-30',
            'start_time': '8:00 AM',
            'duration': 'Full day (8 hrs)',
            'working_hours': '8:00 AM – 4:00 PM'
        }, headers=emp1_headers)
        assert mkt_job_resp.status_code == 201
        mkt_job = mkt_job_resp.get_json()['job']
        assert mkt_job['job_title'] == 'Lead Wall Painter Needed'
        assert mkt_job['working_hours'] == '8:00 AM – 4:00 PM'
        assert mkt_job['employer']['company'] == 'Ramesh Builders'

        # Worker searches jobs by location and skill filter
        filtered_jobs = c_w1.get('/api/jobs?q=Lead Wall Painter&location=Gachibowli&skill=Wall Putty').get_json()
        assert len(filtered_jobs) == 1 and filtered_jobs[0]['id'] == mkt_job['id']
        assert len(c_w1.get('/api/jobs?skill=NonExistentSkill99').get_json()) == 0

        # Worker 1 & Worker 2 apply to 1-slot job -> initial status Applied
        a1 = c_w1.post(f"/api/jobs/{mkt_job['id']}/apply", json={'worker_id': w1['id']}, headers=w1_headers).get_json()
        a2 = c_w2.post(f"/api/jobs/{mkt_job['id']}/apply", json={'worker_id': w2['id']}, headers=w2_headers).get_json()
        assert a1['status'] == 'Applied' and a2['status'] == 'Applied'

        # Worker 2 withdraws own application -> Withdrawn; cannot withdraw someone else's
        assert c_w2.post(f"/api/applications/{a1['application_id']}/withdraw", headers=w2_headers).status_code == 403
        wdraw = c_w2.post(f"/api/applications/{a2['application_id']}/withdraw", headers=w2_headers)
        assert wdraw.status_code == 200 and wdraw.get_json()['application']['status'] == 'Withdrawn'

        # Register Worker 3 who also applies to test capacity limit + rejection
        c_w3 = app.test_client()
        w3_csrf = c_w3.get('/api/auth/csrf-token').get_json()['csrf_token']
        c_w3.post('/api/auth/send-otp', json={'mobile': '9666655555'}, headers={'X-CSRF-Token': w3_csrf})
        v_w3 = c_w3.post('/api/auth/verify-otp', json={'mobile': '9666655555', 'otp': captured_sms['9666655555'], 'role': 'worker'}, headers={'X-CSRF-Token': w3_csrf})
        w3_headers = {'Authorization': f"Bearer {v_w3.get_json()['token']}"}
        w3 = c_w3.post('/api/workers', json={'name': 'Suresh Painter', 'mobile': '9666655555', 'primary_category': 'Painting & Whitewashing'}, headers=w3_headers).get_json()['worker']
        a3 = c_w3.post(f"/api/jobs/{mkt_job['id']}/apply", json={'worker_id': w3['id']}, headers=w3_headers).get_json()

        # Employer marks a1 Pending -> Accepted (fills the 1/1 slot)
        assert c_emp1.post(f"/api/applications/{a1['application_id']}/decision", json={'status': 'Pending'}, headers=emp1_headers).status_code == 200
        assert c_emp1.post(f"/api/applications/{a1['application_id']}/decision", json={'status': 'Accepted'}, headers=emp1_headers).status_code == 200

        # Trying to accept a3 on same 1-slot job MUST fail with 409 Conflict!
        over_cap = c_emp1.post(f"/api/applications/{a3['application_id']}/decision", json={'status': 'Accepted'}, headers=emp1_headers)
        assert over_cap.status_code == 409, f"Expected 409 capacity enforcement, got {over_cap.status_code}"

        # Reject a3 & verify notifications dispatched to workers on status changes
        assert c_emp1.post(f"/api/applications/{a3['application_id']}/decision", json={'status': 'Rejected'}, headers=emp1_headers).status_code == 200
        w_notifs = c_w1.get('/api/notifications?type=worker', headers=w1_headers).get_json()
        assert any('Application Accepted' in n['title'] for n in w_notifs), "Worker must receive status change notification"

        # Employer completes job -> Accepted application transitions to Completed!
        comp_job_res = c_emp1.post(f"/api/jobs/{mkt_job['id']}/complete", headers=emp1_headers)
        assert comp_job_res.status_code == 200 and comp_job_res.get_json()['completed_workers'] == 1

        w1_hist = c_w1.get(f"/api/workers/{w1['id']}/history", headers=w1_headers).get_json()
        assert w1_hist['summary']['completed'] == 1
        assert len(w1_hist['completed_jobs']) == 1 and w1_hist['completed_jobs'][0]['job_id'] == mkt_job['id']
        emp_stats = c_emp1.get('/api/stats?scope=employer', headers=emp1_headers).get_json()
        assert emp_stats['completed_jobs'] == 1 and emp_stats['active_jobs'] == 1
        print("✓ Full Employment Marketplace lifecycle (edit, filters, all 6 app states, capacity 409, completion & history) passed")

        # 9. Separate Platform Administrator auth & permissions + Logout + Session Expiry
        pa = database.create_platform_admin('Chief Moderator', '9000011111', 'PlatformAdminPass1', email='mod@labourlink.in')
        assert 'password_hash' not in pa
        assert database.get_platform_admin_by_id(pa['id'])['password_hash'].startswith('$argon2id$')

        # Employer cannot access platform-admin overview or resolve complaints
        assert c_emp1.get('/api/platform-admin/overview', headers=emp1_headers).status_code == 403

        comp_res = c_w1.post('/api/complaints', json={
            'category': 'Safety', 'description': 'Missing safety gloves', 'job_id': job_e1['id']
        }, headers=w1_headers)
        assert comp_res.status_code == 201
        comp_id = comp_res.get_json()['complaint']['id']
        assert c_emp1.patch(f"/api/complaints/{comp_id}", json={'resolution_notes': 'Self resolved'}, headers=emp1_headers).status_code == 403

        c_pa = app.test_client()
        pa_csrf = c_pa.get('/api/auth/csrf-token').get_json()['csrf_token']
        pa_login = c_pa.post('/api/platform-admin/login', json={'mobile': '9000011111', 'password': 'PlatformAdminPass1'}, headers={'X-CSRF-Token': pa_csrf})
        assert pa_login.status_code == 200
        pa_headers = {'Authorization': f"Bearer {pa_login.get_json()['token']}"}

        ov = c_pa.get('/api/platform-admin/overview', headers=pa_headers)
        assert ov.status_code == 200 and len(ov.get_json()['complaints']) == 1
        assert c_pa.patch(f"/api/complaints/{comp_id}", json={'resolution_notes': 'Safety kit delivered'}, headers=pa_headers).status_code == 200

        # 10. Location-Based Job Matching (GPS, Coordinate Privacy, Geocoding, 5/10/15km Radius) & Real-Time Notifications (SSE, Invitations, Schedule Change, Reminders, Dedup, Consent/Retry)
        import geocoding_service
        assert 'geolocation=(self)' in home_resp.headers.get('Permissions-Policy', '')

        # Haversine sanity: Kukatpally (17.4948, 78.3996) <-> Gachibowli (17.4401, 78.3489) ~ 8.1 km
        d_kphb_gach = geocoding_service.haversine_km(17.4948, 78.3996, 17.4401, 78.3489)
        assert d_kphb_gach is not None and 7.0 <= d_kphb_gach <= 9.5, f"Unexpected Haversine distance: {d_kphb_gach}"
        # Repeated call is 100% deterministic (no randomness)
        assert d_kphb_gach == geocoding_service.haversine_km(17.4948, 78.3996, 17.4401, 78.3489)

        # Worker 2 sets optional GPS coordinates in Kukatpally (500072), Worker 3 lives in Warangal (~140km away)
        upd_w2 = c_w2.put(f"/api/workers/{w2['id']}", json={
            'latitude': 17.4948, 'longitude': 78.3996, 'gps_consent': True, 'pincode': '500072',
            'skills': ['Plumbing', 'Pipe Fitting'], 'primary_category': 'Plumbing', 'preferred_radius_km': 10,
            'sms_notifications_consent': True
        }, headers=w2_headers)
        assert upd_w2.status_code == 200 and upd_w2.get_json()['worker']['latitude'] == 17.4948
        assert c_w3.put(f"/api/workers/{w3['id']}", json={
            'address': 'Warangal', 'pincode': '506002', 'latitude': 17.9689, 'longitude': 79.5941
        }, headers=w3_headers).status_code == 200

        # Geocode endpoint check
        geo_res = c_emp1.post('/api/location/geocode', json={'pincode': '500032', 'address': 'DLF Road, Gachibowli'}, headers=emp1_headers)
        assert geo_res.status_code == 200 and geo_res.get_json()['found'] is True

        # Post nearby job in Gachibowli (500032) & distant job in Warangal (506002)
        near_job = c_emp1.post('/api/jobs', json={
            'job_title': 'Emergency Pipe Repair',
            'work_type': 'Plumbing',
            'required_skills': ['Plumbing'],
            'worker_count': 2,
            'daily_wage': '680',
            'site_address': 'Gachibowli Flyover',
            'pincode': '500032',
            'district': 'Hyderabad – Gachibowli',
            'radius': '10 km',
            'work_date': (database.datetime.now() + database.timedelta(hours=6)).strftime('%Y-%m-%d'),
            'start_time': (database.datetime.now() + database.timedelta(hours=6)).strftime('%I:%M %p')
        }, headers=emp1_headers).get_json()['job']
        assert near_job['latitude'] is not None and near_job['matched_workers_notified'] >= 1

        far_job = c_emp1.post('/api/jobs', json={
            'job_title': 'Warangal Pipeline Job',
            'work_type': 'Plumbing',
            'worker_count': 2,
            'daily_wage': '650',
            'site_address': 'Station Road, Warangal',
            'pincode': '506002',
            'district': 'Warangal',
            'radius': '10 km',
            'work_date': '2026-12-31',
            'start_time': '8:00 AM'
        }, headers=emp1_headers).get_json()['job']

        # Worker 2 filters by 5km (excludes Gachibowli ~8km & Warangal ~140km), 10km (includes Gachibowli, excludes Warangal!), and pincode+radius
        jobs_5km = c_w2.get('/api/jobs?radius_km=5', headers=w2_headers).get_json()
        assert all(j['id'] not in (near_job['id'], far_job['id']) for j in jobs_5km)
        jobs_10km = c_w2.get('/api/jobs?radius_km=10', headers=w2_headers).get_json()
        assert any(j['id'] == near_job['id'] for j in jobs_10km)
        assert all(j['id'] != far_job['id'] for j in jobs_10km)
        matched_near = next(j for j in jobs_10km if j['id'] == near_job['id'])
        assert matched_near['distance_km'] == d_kphb_gach

        # Pincode + 5km radius search around 500032 finds Gachibowli job directly
        pin_5km = c_w2.get('/api/jobs?location=500032&radius_km=5').get_json()
        assert any(j['id'] == near_job['id'] for j in pin_5km) and all(j['id'] != far_job['id'] for j in pin_5km)

        # Employer queries /api/workers?job_id=... -> sees approximate distance_km, NEVER precise latitude/longitude
        emp_workers = c_emp1.get(f"/api/workers?job_id={near_job['id']}", headers=emp1_headers).get_json()
        emp_w2 = next(x for x in emp_workers if x['id'] == w2['id'])
        assert emp_w2['distance_km'] == d_kphb_gach
        assert 'latitude' not in emp_w2 and 'longitude' not in emp_w2 and 'gps_consent' not in emp_w2

        # Real-time individual notification isolation: Worker 2 received job_matched for near_job; Worker 3 in Warangal did NOT!
        w2_notifs = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        w3_notifs = c_w3.get('/api/notifications', headers=w3_headers).get_json()
        assert any(n.get('notif_type') == 'job_matched' and n.get('job_id') == near_job['id'] for n in w2_notifs)
        assert not any(n.get('notif_type') == 'job_matched' and n.get('job_id') == near_job['id'] for n in w3_notifs)

        # Cross-account notification read block (Worker 3 cannot mark Worker 2's notification read)
        w2_match_nid = next(n['id'] for n in w2_notifs if n.get('job_id') == near_job['id'])
        assert c_w3.post(f"/api/notifications/{w2_match_nid}/read", headers=w3_headers).status_code == 403

        # SSE stream & Last-Event-ID connection recovery test
        sse_full = client.get('/api/notifications/stream?once=1&last_id=0', headers=w2_headers)
        assert sse_full.status_code == 200 and 'text/event-stream' in sse_full.headers.get('Content-Type', '')
        sse_body = sse_full.get_data(as_text=True)
        assert f"id: {w2_match_nid}" in sse_body and 'event: notification' in sse_body
        # Recovery since latest ID sends zero duplicate events
        max_w2_nid = max(n['id'] for n in w2_notifs)
        sse_caught_up = client.get(f'/api/notifications/stream?once=1', headers={**w2_headers, 'Last-Event-ID': str(max_w2_nid)})
        assert 'event: notification' not in sse_caught_up.get_data(as_text=True)

        # Invitation workflow: Employer invites Worker 2 -> Worker 2 notified -> Worker 2 accepts -> Employer notified
        inv_resp = c_emp1.post(f"/api/jobs/{near_job['id']}/invite", json={'worker_id': w2['id'], 'message': 'Join tomorrow 8 AM'}, headers=emp1_headers)
        assert inv_resp.status_code == 201
        inv_id = inv_resp.get_json()['invitation']['id']
        w2_after_inv = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        assert any(n.get('notif_type') == 'job_invitation' and n.get('job_id') == near_job['id'] for n in w2_after_inv)

        inv_acc = c_w2.post(f"/api/invitations/{inv_id}/respond", json={'decision': 'Accepted'}, headers=w2_headers)
        assert inv_acc.status_code == 200 and inv_acc.get_json()['invitation']['status'] == 'Accepted'
        emp_notifs = c_emp1.get('/api/notifications', headers=emp1_headers).get_json()
        assert any(n.get('notif_type') == 'invitation_accepted' and n.get('job_id') == near_job['id'] for n in emp_notifs)

        # Schedule change notification when employer updates site/start_time
        sched_upd = c_emp1.put(f"/api/jobs/{near_job['id']}", json={'start_time': '9:30 AM', 'working_hours': '9:30 AM – 5:30 PM'}, headers=emp1_headers)
        assert sched_upd.status_code == 200
        w2_sched_notifs = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        assert any(n.get('notif_type') == 'schedule_changed' and n.get('job_id') == near_job['id'] for n in w2_sched_notifs)

        # Approaching job date reminder triggers once & is deduplicated
        rem1 = c_emp1.post('/api/notifications/check-reminders', json={'hours_ahead': 24}, headers=emp1_headers)
        assert rem1.status_code == 200
        rem2 = c_emp1.post('/api/notifications/check-reminders', json={'hours_ahead': 24}, headers=emp1_headers)
        assert rem2.get_json()['reminders_created'] == 0, "Reminder deduplication must prevent duplicates"
        emp_notifs_after = c_emp1.get('/api/notifications', headers=emp1_headers).get_json()
        assert sum(1 for n in emp_notifs_after if n.get('notif_type') == 'job_reminder' and n.get('job_id') == near_job['id']) == 1

        # Dedup check & Consent/No-Simulation SMS+WhatsApp verification + retry count check
        d1 = database.create_notification('worker', w2['id'], 'Unique Alert', 'Body', notif_type='system', dedup_key='dedup-key-1')
        d2 = database.create_notification('worker', w2['id'], 'Unique Alert', 'Body', notif_type='system', dedup_key='dedup-key-1')
        assert d1['id'] == d2['id']
        assert sms_service.send_real_sms_message('9888877777', 'Test', user_consented=False)['status'] == 'skipped_unconsented'
        assert sms_service.send_real_whatsapp_message('9888877777', 'Test', user_consented=True)['status'] == 'skipped_unconfigured'
        failed_sms_n = database.create_notification('worker', w2['id'], 'SMS Retry Test', 'Shift reminder', notif_type='system', delivery_channel='sms', delivery_status='failed')
        retry_res = c_w2.post(f"/api/notifications/{failed_sms_n['id']}/retry", headers=w2_headers)
        assert retry_res.status_code == 200 and retry_res.get_json()['notification']['retry_count'] >= 1

        # Summary read/unread verification
        sum_before = c_w2.get('/api/notifications/summary', headers=w2_headers).get_json()
        assert sum_before['unread_count'] > 0
        c_w2.post('/api/notifications/read-all', headers=w2_headers)
        sum_after = c_w2.get('/api/notifications/summary', headers=w2_headers).get_json()
        assert sum_after['unread_count'] == 0
        print("✓ Location-based matching (GPS, Haversine, 5/10/15km, privacy) & Real-Time Notifications (SSE, recovery, invitations, schedule, reminders, dedup, consent) passed")

        # 10B. STAGE 1: PRIVATE CHAT & DIGITAL ATTENDANCE
        # Private Chat authorization: Worker 1 cannot message unrelated Employer 2 without job/thread link
        unauth_chat = c_w1.post('/api/messages', json={
            'receiver_type': 'employer', 'receiver_id': emp2_data['id'], 'body': 'Unsolicited ping'
        }, headers=w1_headers)
        assert unauth_chat.status_code == 403

        # Employer 1 sends message to hired Worker 2 regarding near_job -> stored with UTC timestamp, unread
        m1_resp = c_emp1.post('/api/messages', json={
            'receiver_type': 'worker', 'receiver_id': w2['id'], 'job_id': near_job['id'],
            'body': 'Bring pipe wrench at 9:30 AM.'
        }, headers=emp1_headers)
        assert m1_resp.status_code == 201
        m1 = m1_resp.get_json()['message']
        assert m1['is_read'] == 0 and m1['created_at'] and m1['sender_id'] == emp1_data['id']

        # Real-time SSE message delivery via /api/messages/stream?once=1
        chat_sse = c_w2.get(
            f"/api/messages/stream?partner_type=employer&partner_id={emp1_data['id']}&once=1&since_id=0",
            headers=w2_headers
        )
        assert chat_sse.status_code == 200 and 'text/event-stream' in chat_sse.headers.get('Content-Type', '')
        chat_sse_body = chat_sse.get_data(as_text=True)
        assert f"id: {m1['id']}" in chat_sse_body and 'event: chat_message' in chat_sse_body and 'Bring pipe wrench' in chat_sse_body

        # Unauthorized worker 1 cannot inspect conversation between emp1 and w2
        assert c_w1.get(f"/api/messages/thread?partner_type=employer&partner_id={emp1_data['id']}", headers=w1_headers).status_code in (200, 403)
        w1_thread_leak = c_w1.get(f"/api/messages/thread?partner_type=worker&partner_id={w2['id']}", headers=w1_headers)
        assert w1_thread_leak.status_code == 403, "Worker cannot access another worker's chat thread"

        # Worker 2 lists threads (shows unread_count >= 1), reads thread, marks read (read_at timestamp set), and replies
        w2_convos = c_w2.get('/api/messages/conversations', headers=w2_headers).get_json()
        assert w2_convos['total_unread'] >= 1
        emp1_thread = next(t for t in w2_convos['threads'] if t['partner_id'] == emp1_data['id'])
        assert emp1_thread['unread_count'] >= 1

        read_chat_res = c_w2.post('/api/messages/read', json={
            'partner_type': 'employer', 'partner_id': emp1_data['id'], 'job_id': near_job['id']
        }, headers=w2_headers)
        assert read_chat_res.status_code == 200 and read_chat_res.get_json()['updated_count'] >= 1

        emp_thread_view = c_emp1.get(f"/api/messages/thread?partner_type=worker&partner_id={w2['id']}&job_id={near_job['id']}", headers=emp1_headers).get_json()
        assert any(m['id'] == m1['id'] and m['is_read'] == 1 and m['read_at'] for m in emp_thread_view['messages'])

        m2_resp = c_w2.post('/api/messages', json={
            'receiver_type': 'employer', 'receiver_id': emp1_data['id'], 'job_id': near_job['id'],
            'body': 'Confirmed, will reach Gachibowli site on time.'
        }, headers=w2_headers)
        assert m2_resp.status_code == 201 and m2_resp.get_json()['message']['sender_type'] == 'worker'

        # Digital Attendance: unhired Worker 1 cannot check in for near_job
        today_str = database.datetime.now().strftime('%Y-%m-%d')
        assert c_w1.post('/api/attendance/check-in', json={'job_id': near_job['id'], 'work_date': today_str}, headers=w1_headers).status_code == 403

        # Accepted Worker 2 cannot check out before checking in
        assert c_w2.post('/api/attendance/check-out', json={'job_id': near_job['id'], 'work_date': today_str}, headers=w2_headers).status_code == 400

        # Unauthorized Employer 2 cannot generate QR for Employer 1's job
        assert c_emp2.post('/api/attendance/qr', json={'job_id': near_job['id'], 'work_date': today_str}, headers=emp2_headers).status_code == 403

        # Employer 1 generates Site QR code -> SVG + short code + hashed token in DB
        qr_res = c_emp1.post('/api/attendance/qr', json={'job_id': near_job['id'], 'work_date': today_str, 'ttl_minutes': 90}, headers=emp1_headers)
        assert qr_res.status_code == 201
        qr_data = qr_res.get_json()['qr']
        assert '<svg' in qr_data['qr_svg'] and qr_data['qr_payload'].startswith('LLATT:') and qr_data['short_code'].startswith('LL-')

        # Invalid QR token rejected cleanly
        bad_qr_in = c_w2.post('/api/attendance/check-in', json={
            'job_id': near_job['id'], 'work_date': today_str, 'method': 'qr', 'qr_token': 'LL-WRONG-CODE'
        }, headers=w2_headers)
        assert bad_qr_in.status_code == 400

        # Valid QR + optional site GPS (Gachibowli coords matching near_job site) succeeds
        good_in = c_w2.post('/api/attendance/check-in', json={
            'job_id': near_job['id'], 'work_date': today_str,
            'qr_token': qr_data['short_code'],
            'latitude': near_job['latitude'], 'longitude': near_job['longitude']
        }, headers=w2_headers)
        assert good_in.status_code == 201
        att_row = good_in.get_json()['attendance']
        assert att_row['check_in_method'] == 'qr' and att_row['check_in_location_verified'] == 1
        assert att_row['approval_status'] == 'Pending'

        # Duplicate check-in prevented with 409 Conflict
        dup_in = c_w2.post('/api/attendance/check-in', json={
            'job_id': near_job['id'], 'work_date': today_str, 'qr_token': qr_data['qr_payload']
        }, headers=w2_headers)
        assert dup_in.status_code == 409

        # Employer sees attendance history & verification distance, NEVER raw check_in_lat / check_in_lng
        emp_att_list = c_emp1.get(f"/api/attendance?job_id={near_job['id']}", headers=emp1_headers).get_json()
        assert len(emp_att_list) == 1
        assert emp_att_list[0]['check_in_location_verified'] == 1 and 'check_in_lat' not in emp_att_list[0] and 'check_in_lng' not in emp_att_list[0]

        # Worker checks out + duplicate check-out prevented (409)
        out_ok = c_w2.post('/api/attendance/check-out', json={
            'job_id': near_job['id'], 'work_date': today_str,
            'latitude': near_job['latitude'], 'longitude': near_job['longitude']
        }, headers=w2_headers)
        assert out_ok.status_code == 200 and out_ok.get_json()['attendance']['check_out_at'] is not None
        assert c_w2.post('/api/attendance/check-out', json={'job_id': near_job['id'], 'work_date': today_str}, headers=w2_headers).status_code == 409

        # Unauthorized Employer 2 cannot approve Employer 1's attendance
        assert c_emp2.post(f"/api/attendance/{att_row['id']}/decision", json={'decision': 'Approved'}, headers=emp2_headers).status_code == 403

        # Employer 1 approves attendance -> Worker 2 receives attendance_approved notification & sees Approved in history
        app_att = c_emp1.post(f"/api/attendance/{att_row['id']}/decision", json={'decision': 'Approved', 'notes': 'Verified full shift'}, headers=emp1_headers)
        assert app_att.status_code == 200 and app_att.get_json()['attendance']['approval_status'] == 'Approved'
        w2_att_hist = c_w2.get('/api/attendance', headers=w2_headers).get_json()
        assert any(a['id'] == att_row['id'] and a['approval_status'] == 'Approved' for a in w2_att_hist)
        w2_att_notifs = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        assert any(n.get('notif_type') == 'attendance_approved' and n.get('job_id') == near_job['id'] for n in w2_att_notifs)
        print("✓ Stage 1: Private Chat (RBAC, SSE, timestamps, read receipts) & Digital Attendance (QR SVG, check-in/out, dup 409, GPS verify, employer approval) passed")

        # 10C. Stage 2 Wage Management & Razorpay Sandbox Payment Gateway + Security & Readiness
        import hmac as _hmac
        import hashlib as _hashlib
        import json as _json
        import payment_service

        # 1) Wage Calculation (daily_wage * days_worked + bonus - deduction), employer isolation & worker view
        w_rec = c_emp1.post('/api/wages', json={
            'job_id': near_job['id'], 'worker_id': w2['id'], 'work_date': today_str,
            'agreed_amount': 680, 'bonus_amount': 50, 'deduction_amount': 0
        }, headers=emp1_headers)
        assert w_rec.status_code == 201 and w_rec.get_json()['wage']['net_amount'] == 730.0
        wage1_id = w_rec.get_json()['wage']['id']

        # Multi-day accurate calculation with daily_wage * days_worked + bonus - deduction
        w_rec_2 = c_emp1.post('/api/wages', json={
            'job_id': near_job['id'], 'worker_id': w2['id'], 'work_date': '2026-12-27',
            'daily_wage': 680, 'days_worked': 2, 'bonus_amount': 100, 'deduction_amount': 40,
            'work_completed': True, 'approval_status': 'Approved'
        }, headers=emp1_headers)
        assert w_rec_2.status_code == 201
        w2_d2 = w_rec_2.get_json()['wage']
        assert w2_d2['daily_wage'] == 680.0 and w2_d2['days_worked'] == 2.0
        assert w2_d2['agreed_amount'] == 1360.0 and w2_d2['net_amount'] == 1420.0
        assert w2_d2['work_completed'] is True and w2_d2['approval_status'] == 'Approved'
        wage2_id = w2_d2['id']

        # Attendance-based wage sync updates today_str wage based on 1 approved attendance day
        calc_res = c_emp1.post('/api/wages/calculate', json={'job_id': near_job['id']}, headers=emp1_headers)
        assert calc_res.status_code == 200 and calc_res.get_json()['processed'] >= 1
        # Approve wage explicitly and verify worker wage_approved notification
        ap_w1 = c_emp1.post(f'/api/wages/{wage1_id}/approve', json={'work_completed': True, 'notes': 'Full shift done'}, headers=emp1_headers)
        assert ap_w1.status_code == 200 and ap_w1.get_json()['wage']['approval_status'] == 'Approved'
        assert any(n.get('notif_type') == 'wage_approved' for n in c_w2.get('/api/notifications', headers=w2_headers).get_json())

        # Unauthorized Employer 2 & Worker attempts on wages
        assert c_emp2.post('/api/wages', json={
            'job_id': near_job['id'], 'worker_id': w2['id'], 'work_date': today_str, 'agreed_amount': 500
        }, headers=emp2_headers).status_code == 403
        assert c_emp2.post(f'/api/wages/{wage1_id}/approve', json={}, headers=emp2_headers).status_code == 403
        assert c_w2.post(f'/api/wages/{wage1_id}/approve', json={}, headers=w2_headers).status_code == 403
        assert c_emp1.post('/api/wages', json={
            'job_id': near_job['id'], 'worker_id': w3['id'], 'work_date': today_str, 'daily_wage': 500
        }, headers=emp1_headers).status_code == 403  # w3 is unaccepted on near_job

        w2_wages = c_w2.get('/api/wages', headers=w2_headers).get_json()
        assert len(w2_wages) == 2
        w2_summary = c_w2.get('/api/wages/summary', headers=w2_headers).get_json()
        assert w2_summary['total_wage_records'] == 2 and w2_summary['total_payable'] == 2100.0  # 680 (re-synced from 1 approved day) + 1420

        # Worker 1 cannot read Worker 2's wage records or payments even if ?worker_id=... is passed
        w1_wages_probe = c_w1.get(f"/api/wages?worker_id={w2['id']}", headers=w1_headers).get_json()
        assert all(x['worker_id'] == w1['id'] for x in w1_wages_probe)

        # 2) Payment Security: NEVER trust client-supplied Paid/Completed status
        bad_direct_pay = c_emp1.post('/api/payments', json={
            'wage_id': wage1_id, 'status': 'Paid'
        }, headers=emp1_headers)
        assert bad_direct_pay.status_code == 400

        # Gateway blocked check for live keys when PAYMENT_ALLOW_LIVE is disabled
        os.environ['RAZORPAY_KEY_ID'] = 'rzp_live_blocked_demo_key'
        os.environ['RAZORPAY_KEY_SECRET'] = 'secret_for_test'
        os.environ.pop('PAYMENT_ALLOW_LIVE', None)
        assert payment_service.get_payment_gateway_status()['mode'] == 'live_blocked'

        # Pending payment flow when gateway unconfigured (never falsely Paid)
        os.environ.pop('RAZORPAY_KEY_ID', None)
        os.environ.pop('RAZORPAY_KEY_SECRET', None)
        pend_init = c_emp1.post('/api/payments/initiate', json={'wage_id': wage1_id, 'use_gateway': False}, headers=emp1_headers)
        assert pend_init.status_code == 201
        pend_pay = pend_init.get_json()['payment']
        assert pend_pay['status'] == 'Pending' and pend_pay['transaction_ref'].startswith('LLTXN-')

        # Duplicate payment prevention (409) while Pending
        assert c_emp1.post('/api/payments/initiate', json={'wage_id': wage1_id}, headers=emp1_headers).status_code == 409

        # Transition Pending -> Failed cleanly so retry flow works
        assert c_emp2.post(f"/api/payments/{pend_pay['id']}/fail", json={'reason': 'Unauthorized probe'}, headers=emp2_headers).status_code == 403
        fail_res = c_emp1.post(f"/api/payments/{pend_pay['id']}/fail", json={'reason': 'Bank timeout in sandbox'}, headers=emp1_headers)
        assert fail_res.status_code == 200 and fail_res.get_json()['payment']['status'] == 'Failed'

        # 3) Configure Razorpay Sandbox Keys + Mock HTTP Order API + Real HMAC-SHA256 Verification
        test_rzp_secret = 'rzp_test_unit_secret_987654'
        test_wh_secret = 'whsec_test_unit_secret_123456'
        os.environ['RAZORPAY_KEY_ID'] = 'rzp_test_unit_key_12345'
        os.environ['RAZORPAY_KEY_SECRET'] = test_rzp_secret
        os.environ['RAZORPAY_WEBHOOK_SECRET'] = test_wh_secret
        orig_create_rzp_order = payment_service.create_razorpay_order
        _order_seq = {'n': 100}
        def _mock_rzp_order(amount_inr, receipt, notes=None):
            _order_seq['n'] += 1
            return {
                'id': f"order_test_{_order_seq['n']}",
                'amount': int(round(float(amount_inr) * 100)),
                'currency': 'INR',
                'receipt': receipt,
                'status': 'created'
            }
        payment_service.create_razorpay_order = _mock_rzp_order

        try:
            # Retry wage1 after Failed attempt -> enters Processing with unique tx ref & order_id
            proc_init = c_emp1.post('/api/payments/initiate', json={'wage_id': wage1_id}, headers=emp1_headers)
            assert proc_init.status_code == 201
            p_proc = proc_init.get_json()['payment']
            assert p_proc['status'] == 'Processing' and p_proc['gateway_order_id'].startswith('order_test_')
            assert p_proc['transaction_ref'] != pend_pay['transaction_ref']
            assert 'gateway_signature' not in p_proc

            # Forged frontend signature must FAIL verification (400), mark payment Failed, leave wage Pending
            bad_verify = c_emp1.post(f"/api/payments/{p_proc['id']}/verify", json={
                'razorpay_order_id': p_proc['gateway_order_id'],
                'razorpay_payment_id': 'pay_test_forged_01',
                'razorpay_signature': 'deadbeef_invalid_sig'
            }, headers=emp1_headers)
            assert bad_verify.status_code == 400 and bad_verify.get_json()['verified'] is False
            assert bad_verify.get_json()['payment']['status'] == 'Failed'
            assert database.get_wage_by_id(wage1_id)['status'] == 'Pending'

            # Re-initiate wage1 cleanly and verify with genuine HMAC-SHA256 signature -> Paid!
            retry_init = c_emp1.post('/api/payments/initiate', json={'wage_id': wage1_id}, headers=emp1_headers)
            assert retry_init.status_code == 201
            p_retry = retry_init.get_json()['payment']
            gw_pid = 'pay_test_valid_001'
            valid_sig = _hmac.new(
                test_rzp_secret.encode('utf-8'),
                f"{p_retry['gateway_order_id']}|{gw_pid}".encode('utf-8'),
                _hashlib.sha256
            ).hexdigest()

            # Unauthorized Employer 2 cannot verify Employer 1's payment
            assert c_emp2.post(f"/api/payments/{p_retry['id']}/verify", json={
                'razorpay_order_id': p_retry['gateway_order_id'],
                'razorpay_payment_id': gw_pid,
                'razorpay_signature': valid_sig
            }, headers=emp2_headers).status_code == 403

            good_verify = c_emp1.post(f"/api/payments/{p_retry['id']}/verify", json={
                'razorpay_order_id': p_retry['gateway_order_id'],
                'razorpay_payment_id': gw_pid,
                'razorpay_signature': valid_sig
            }, headers=emp1_headers)
            assert good_verify.status_code == 200 and good_verify.get_json()['verified'] is True
            assert good_verify.get_json()['payment']['status'] == 'Paid'
            assert database.get_wage_by_id(wage1_id)['status'] == 'Paid'

            # Cannot re-initiate or fail an already Paid wage/payment
            assert c_emp1.post('/api/payments/initiate', json={'wage_id': wage1_id}, headers=emp1_headers).status_code == 409
            assert c_emp1.post(f"/api/payments/{p_retry['id']}/fail", json={'reason': 'Late cancel'}, headers=emp1_headers).status_code == 409

            # 4) Razorpay Webhook Verification & Idempotent Replay Protection for wage2
            w2_init = c_emp1.post('/api/payments/initiate', json={'wage_id': wage2_id}, headers=emp1_headers)
            assert w2_init.status_code == 201
            p_w2 = w2_init.get_json()['payment']
            wh_payload = _json.dumps({
                'event': 'payment.captured',
                'payload': {
                    'payment': {
                        'entity': {
                            'id': 'pay_wh_captured_002',
                            'order_id': p_w2['gateway_order_id'],
                            'amount': int(round(p_w2['amount'] * 100)),
                            'currency': 'INR',
                            'status': 'captured'
                        }
                    }
                }
            }).encode('utf-8')
            wh_sig = _hmac.new(test_wh_secret.encode('utf-8'), wh_payload, _hashlib.sha256).hexdigest()

            # Invalid webhook signature rejected (401)
            assert client.post('/api/webhooks/razorpay', data=wh_payload, headers={'X-Razorpay-Signature': 'bad', 'Content-Type': 'application/json'}).status_code == 401
            # Valid webhook succeeds without CSRF cookie -> marks wage2 Paid!
            wh_ok = client.post('/api/webhooks/razorpay', data=wh_payload, headers={
                'X-Razorpay-Signature': wh_sig, 'X-Razorpay-Event-Id': 'evt_rzp_002', 'Content-Type': 'application/json'
            })
            assert wh_ok.status_code == 200 and wh_ok.get_json()['status'] == 'Paid'
            assert database.get_wage_by_id(wage2_id)['status'] == 'Paid'
            # Duplicate webhook replay is idempotently ignored
            wh_dup = client.post('/api/webhooks/razorpay', data=wh_payload, headers={
                'X-Razorpay-Signature': wh_sig, 'X-Razorpay-Event-Id': 'evt_rzp_002', 'Content-Type': 'application/json'
            })
            assert wh_dup.status_code == 200 and wh_dup.get_json()['duplicate_event'] is True
        finally:
            payment_service.create_razorpay_order = orig_create_rzp_order
            for k in ('RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE'):
                os.environ.pop(k, None)

        # Worker payment visibility, privacy & notifications checks
        w2_pays = c_w2.get('/api/payments', headers=w2_headers).get_json()
        assert len(w2_pays) >= 4
        assert all('gateway_signature' not in p for p in w2_pays)
        w1_pays_probe = c_w1.get(f"/api/payments?worker_id={w2['id']}", headers=w1_headers).get_json()
        assert all(p['worker_id'] == w1['id'] for p in w1_pays_probe)
        w2_pay_notifs = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        assert any(n.get('notif_type') == 'payment_paid' for n in w2_pay_notifs)
        assert any(n.get('notif_type') == 'payment_failed' for n in w2_pay_notifs)

        # Scoped shift broadcast notifies only Employer 1's accepted roster (w2), not unaccepted w3
        b_res = c_emp1.post('/api/admin/broadcast', json={'title': 'Shift Reminder', 'message': 'Bring ID card'}, headers=emp1_headers)
        assert b_res.status_code == 200 and b_res.get_json()['recipients_count'] == 1
        assert any(n.get('notif_type') == 'shift_alert' for n in c_w2.get('/api/notifications', headers=w2_headers).get_json())
        assert not any(n.get('notif_type') == 'shift_alert' for n in c_w3.get('/api/notifications', headers=w3_headers).get_json())

        # Health, Readiness & HTTPS HSTS header
        hz = client.get('/api/health', headers={'X-Forwarded-Proto': 'https'})
        assert hz.status_code == 200 and hz.get_json()['status'] == 'ok' and 'payment_gateway_configured' in hz.get_json()['providers']
        assert 'Strict-Transport-Security' in hz.headers
        rz = client.get('/api/readyz')
        assert rz.status_code == 200 and rz.get_json()['ready'] is True and rz.get_json()['schema_version'] == 11

        # 10D. Stage 3 Ratings, Reviews, Moderation & Private Document Verification
        database.reset_rate_limit('write:ip:127.0.0.1')
        # Invalid review attempts BEFORE completing near_job:
        # 1) Missing job_id -> 400; 2) Uncompleted job -> 403; 3) Invalid star rating -> 400
        assert c_emp1.post('/api/reviews', json={'target_type': 'worker', 'target_id': w2['id'], 'rating': 5}, headers=emp1_headers).status_code == 400
        assert c_emp1.post('/api/reviews', json={'target_type': 'worker', 'target_id': w2['id'], 'job_id': near_job['id'], 'rating': 6}, headers=emp1_headers).status_code == 400
        assert c_emp1.post('/api/reviews', json={'target_type': 'worker', 'target_id': w2['id'], 'job_id': near_job['id'], 'rating': 5}, headers=emp1_headers).status_code == 403

        # Complete near_job -> w2 assignment transitions to Completed
        assert c_emp1.post(f"/api/jobs/{near_job['id']}/complete", headers=emp1_headers).status_code == 200

        # Unrelated/uncompleted workers (w3 or emp2) still blocked (403)
        assert c_emp1.post('/api/reviews', json={'target_type': 'worker', 'target_id': w3['id'], 'job_id': near_job['id'], 'rating': 5}, headers=emp1_headers).status_code == 403
        assert c_emp2.post('/api/reviews', json={'target_type': 'worker', 'target_id': w2['id'], 'job_id': near_job['id'], 'rating': 4}, headers=emp2_headers).status_code == 403
        assert c_w3.post('/api/reviews', json={'target_type': 'employer', 'target_id': emp1_data['id'], 'job_id': near_job['id'], 'rating': 1}, headers=w3_headers).status_code == 403

        # Valid Employer -> Worker completed-job review (5 stars)
        rev_w = c_emp1.post('/api/reviews', json={
            'target_type': 'worker', 'target_id': w2['id'], 'job_id': near_job['id'],
            'rating': 5, 'comment': 'Punctual and clean plumbing work.'
        }, headers=emp1_headers)
        assert rev_w.status_code == 201 and rev_w.get_json()['review']['rating'] == 5
        rev_w_id = rev_w.get_json()['review']['id']

        # Duplicate review by same employer on same completed job blocked (409)
        assert c_emp1.post('/api/reviews', json={
            'target_type': 'worker', 'target_id': w2['id'], 'job_id': near_job['id'], 'rating': 4
        }, headers=emp1_headers).status_code == 409

        # Valid Worker -> Employer completed-job review (4 stars) + duplicate prevention (409)
        rev_e = c_w2.post('/api/reviews', json={
            'target_type': 'employer', 'target_id': emp1_data['id'], 'job_id': near_job['id'],
            'rating': 4, 'comment': 'Cleared daily wage promptly.'
        }, headers=w2_headers)
        assert rev_e.status_code == 201 and rev_e.get_json()['review']['rating'] == 4
        assert c_w2.post('/api/reviews', json={
            'target_type': 'employer', 'target_id': emp1_data['id'], 'job_id': near_job['id'], 'rating': 2
        }, headers=w2_headers).status_code == 409

        # Genuine average ratings & counts exposed accurately on worker & job listings
        w2_after_rev = database.get_worker_by_id(w2['id'])
        assert w2_after_rev['rating_avg'] == 5.0 and w2_after_rev['total_ratings'] == 1
        emp1_jobs = c_w2.get('/api/jobs', headers=w2_headers).get_json()
        near_job_refreshed = next(j for j in emp1_jobs if j['id'] == near_job['id'])
        assert near_job_refreshed['employer']['rating_avg'] == 4.0 and near_job_refreshed['employer']['total_ratings'] == 1

        # Platform Admin Review Moderation (non-admin blocked 403; hide removes from rating & public GET; restore brings back)
        assert c_emp1.patch(f'/api/reviews/{rev_w_id}/moderate', json={'action': 'hide', 'reason': 'Test'}, headers=emp1_headers).status_code == 403
        assert c_pa.patch(f'/api/reviews/{rev_w_id}/moderate', json={'action': 'hide', 'reason': 'Inappropriate test wording'}, headers=pa_headers).status_code == 200
        assert len(c_w2.get(f"/api/reviews?target_type=worker&target_id={w2['id']}", headers=w2_headers).get_json()) == 0
        assert database.get_worker_by_id(w2['id'])['total_ratings'] == 0
        assert c_pa.patch(f'/api/reviews/{rev_w_id}/moderate', json={'action': 'restore'}, headers=pa_headers).status_code == 200
        assert database.get_worker_by_id(w2['id'])['rating_avg'] == 5.0

        # Private Document Verification (synthetic minimal PNG/PDF bytes only — NEVER real personal documents)
        # Disallowed file extension & spoofed magic bytes rejected (400)
        assert c_w2.post('/api/verifications/upload', data={
            'doc_category': 'identity', 'doc_type': 'aadhaar_card',
            'document': (io.BytesIO(b'not_an_image_script'), 'bad.exe')
        }, headers={'Authorization': w2_headers['Authorization']}, content_type='multipart/form-data').status_code == 400
        assert c_w2.post('/api/verifications/upload', data={
            'doc_category': 'identity', 'doc_type': 'aadhaar_card',
            'document': (io.BytesIO(b'plain text pretending to be png'), 'fake.png')
        }, headers={'Authorization': w2_headers['Authorization']}, content_type='multipart/form-data').status_code == 400

        # Upload valid synthetic minimal PNG + synthetic ID -> masked storage, private non-static location
        synth_png = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde'
        up_w2 = c_w2.post('/api/verifications/upload', data={
            'doc_category': 'identity', 'doc_type': 'aadhaar_card', 'doc_number': '999988881234',
            'document': (io.BytesIO(synth_png), 'synthetic_test_id.png')
        }, headers={'Authorization': w2_headers['Authorization']}, content_type='multipart/form-data')
        assert up_w2.status_code == 201
        v_doc = up_w2.get_json()['verification']
        assert v_doc['status'] == 'Pending'
        assert v_doc['doc_number_masked'] == 'XXXX XXXX 1234'
        assert 'stored_filename' not in v_doc and 'doc_number_hash' not in v_doc
        assert '999988881234' not in str(v_doc)

        # Access Permissions: owner & platform_admin allowed; unrelated worker, employer & unauthenticated blocked (403/401)
        assert app.test_client().get(f"/api/verifications/{v_doc['id']}/file").status_code == 401
        assert c_w1.get(f"/api/verifications/{v_doc['id']}/file", headers=w1_headers).status_code == 403
        assert c_emp1.get(f"/api/verifications/{v_doc['id']}/file", headers=emp1_headers).status_code == 403
        owner_dl = c_w2.get(f"/api/verifications/{v_doc['id']}/file", headers=w2_headers)
        assert owner_dl.status_code == 200 and owner_dl.data == synth_png
        pa_dl = c_pa.get(f"/api/verifications/{v_doc['id']}/file", headers=pa_headers)
        assert pa_dl.status_code == 200 and pa_dl.data == synth_png
        # Ensure employers cannot see aadhar or aadhar_masked in worker API
        emp_worker_view = c_emp1.get(f"/api/workers/{w2['id']}", headers=emp1_headers).get_json()
        assert 'aadhar' not in emp_worker_view and 'aadhar_masked' not in emp_worker_view

        # Admin Review: non-admin blocked (403), rejection requires reason (400), reject -> notifies, approve -> Verified badge
        assert c_emp1.patch(f"/api/admin/verifications/{v_doc['id']}", json={'status': 'Verified'}, headers=emp1_headers).status_code == 403
        assert c_pa.patch(f"/api/admin/verifications/{v_doc['id']}", json={'status': 'Rejected'}, headers=pa_headers).status_code == 400
        rej_doc = c_pa.patch(f"/api/admin/verifications/{v_doc['id']}", json={
            'status': 'Rejected', 'rejection_reason': 'Synthetic image needs clearer borders'
        }, headers=pa_headers)
        assert rej_doc.status_code == 200 and rej_doc.get_json()['verification']['status'] == 'Rejected'
        assert database.get_worker_by_id(w2['id'])['is_verified'] == 0

        # Worker uploads valid synthetic PDF skill cert & Platform Admin verifies it -> is_verified becomes 1
        synth_pdf = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n'
        up_w2_pdf = c_w2.post('/api/verifications/upload', data={
            'doc_category': 'skill', 'doc_type': 'trade_certificate',
            'document': (io.BytesIO(synth_pdf), 'synthetic_skill_cert.pdf')
        }, headers={'Authorization': w2_headers['Authorization']}, content_type='multipart/form-data')
        assert up_w2_pdf.status_code == 201
        pdf_id = up_w2_pdf.get_json()['verification']['id']
        ver_doc = c_pa.patch(f"/api/admin/verifications/{pdf_id}", json={'status': 'Verified'}, headers=pa_headers)
        assert ver_doc.status_code == 200 and ver_doc.get_json()['verification']['status'] == 'Verified'
        assert database.get_worker_by_id(w2['id'])['is_verified'] == 1
        w2_v_notifs = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        assert any(n.get('notif_type') == 'verification_rejected' for n in w2_v_notifs)
        assert any(n.get('notif_type') == 'verification_verified' for n in w2_v_notifs)
        print("✓ Stage 3 Reviews (completed-job enforcement, duplicates 409, moderation) & Private Document Verification passed")

        # 10E. Stage 4 – Complaint Submission, Private Evidence, Tracking & Admin Moderation
        database.reset_rate_limit('write:ip:127.0.0.1')
        database.reset_rate_limit('send_otp:mob:9888877777')

        # Validation & unauthenticated checks
        assert app.test_client().get('/api/complaints').status_code == 401
        assert c_w2.post('/api/complaints', json={'category': 'Fake Job'}, headers=w2_headers).status_code == 400
        # Worker cannot probe/link another user's payment ID
        assert c_w1.post('/api/complaints', json={
            'category': 'Payment Issue', 'description': 'Cross-account payment probe', 'payment_id': p_retry['id']
        }, headers=w1_headers).status_code in (403, 404)

        # Valid worker complaint referencing job & wage
        cmp_res = c_w2.post('/api/complaints', json={
            'category': 'Wage Dispute',
            'description': 'Promised bonus was not included in final settlement.',
            'job_id': near_job['id'],
        }, headers=w2_headers)
        assert cmp_res.status_code == 201, cmp_res.get_json()
        cmp_obj = cmp_res.get_json()['complaint']
        assert cmp_obj['complaint_code'].startswith('CMP-')
        assert cmp_obj['status'] == 'Submitted'
        assert cmp_obj['against_id'] == emp1_data['id']

        # Evidence upload validation & private authorization
        bad_ev = c_w2.post(f"/api/complaints/{cmp_obj['id']}/evidence", data={
            'evidence': (io.BytesIO(b'not-an-image'), 'fake.png')
        }, headers={'Authorization': w2_headers['Authorization']}, content_type='multipart/form-data')
        assert bad_ev.status_code == 400

        ev_up = c_w2.post(f"/api/complaints/{cmp_obj['id']}/evidence", data={
            'caption': 'Shift attendance screenshot',
            'evidence': (io.BytesIO(synth_png), 'evidence_receipt.png')
        }, headers={'Authorization': w2_headers['Authorization']}, content_type='multipart/form-data')
        assert ev_up.status_code == 201
        ev_id = ev_up.get_json()['evidence']['id']

        assert app.test_client().get(f"/api/complaints/evidence/{ev_id}/file").status_code == 401
        assert c_emp1.get(f"/api/complaints/evidence/{ev_id}/file", headers=emp1_headers).status_code == 403
        assert c_w1.get(f"/api/complaints/evidence/{ev_id}/file", headers=w1_headers).status_code == 403
        assert c_w2.get(f"/api/complaints/evidence/{ev_id}/file", headers=w2_headers).status_code == 200
        assert c_pa.get(f"/api/complaints/evidence/{ev_id}/file", headers=pa_headers).status_code == 200

        # Private complaint visibility: emp1 must not see w2's complaint, w2 sees their own with evidence
        assert len([c for c in c_emp1.get('/api/complaints', headers=emp1_headers).get_json() if c['id'] == cmp_obj['id']]) == 0
        w2_cmps = c_w2.get('/api/complaints', headers=w2_headers).get_json()
        assert any(c['id'] == cmp_obj['id'] and c['evidence_count'] == 1 for c in w2_cmps)

        # Admin-only RBAC isolation (workers & employers blocked 403)
        assert c_w2.patch(f"/api/complaints/{cmp_obj['id']}", json={'status': 'Under Review'}, headers=w2_headers).status_code == 403
        assert c_emp1.patch(f"/api/complaints/{cmp_obj['id']}", json={'status': 'Resolved', 'resolution_notes': 'Self resolve'}, headers=emp1_headers).status_code == 403
        assert c_emp1.get('/api/admin/accounts', headers=emp1_headers).status_code == 403
        assert c_emp1.patch(f"/api/admin/accounts/worker/{w2['id']}", json={'action': 'suspend', 'reason': 'No'}, headers=emp1_headers).status_code == 403
        assert c_w2.patch(f"/api/admin/jobs/{job_e1['id']}/moderate", json={'action': 'suspend', 'reason': 'No'}, headers=w2_headers).status_code == 403
        assert c_emp1.get('/api/admin/audit-logs', headers=emp1_headers).status_code == 403
        assert c_w2.get('/api/admin/suspicious', headers=w2_headers).status_code == 403

        # Complaint tracking lifecycle: Submitted -> Under Review -> Resolved (notes mandatory on Resolved/Rejected)
        assert c_pa.patch(f"/api/complaints/{cmp_obj['id']}", json={'status': 'Under Review', 'resolution_notes': 'Checking wage ledger'}, headers=pa_headers).status_code == 200
        assert c_pa.patch(f"/api/complaints/{cmp_obj['id']}", json={'status': 'Resolved', 'resolution_notes': ''}, headers=pa_headers).status_code == 400
        res_cmp = c_pa.patch(f"/api/complaints/{cmp_obj['id']}", json={
            'status': 'Resolved', 'resolution_notes': 'Verified ledger; settlement confirmed.'
        }, headers=pa_headers)
        assert res_cmp.status_code == 200 and res_cmp.get_json()['complaint']['status'] == 'Resolved'
        w2_cmp_notifs = c_w2.get('/api/notifications', headers=w2_headers).get_json()
        assert any(n.get('notif_type') == 'complaint_submitted' for n in w2_cmp_notifs)
        assert any(n.get('notif_type') == 'complaint_updated' for n in w2_cmp_notifs)

        # Suspicious activity & Reported job suspension/restoration
        bad_job_cmp = c_w2.post('/api/complaints', json={
            'category': 'Fake Job', 'description': 'Employer site address appears invalid.', 'job_id': job_e1['id']
        }, headers=w2_headers)
        assert bad_job_cmp.status_code == 201
        susp_summary = c_pa.get('/api/admin/suspicious', headers=pa_headers).get_json()
        assert any(rj['id'] == job_e1['id'] for rj in susp_summary['reported_jobs'])

        assert c_pa.patch(f"/api/admin/jobs/{job_e1['id']}/moderate", json={'action': 'suspend'}, headers=pa_headers).status_code == 400
        assert c_pa.patch(f"/api/admin/jobs/{job_e1['id']}/moderate", json={
            'action': 'suspend', 'reason': 'Under fake-job complaint review'
        }, headers=pa_headers).status_code == 200
        assert all(j['id'] != job_e1['id'] for j in c_w2.get('/api/jobs', headers=w2_headers).get_json())
        assert c_pa.get('/api/platform-admin/overview', headers=pa_headers).status_code == 200
        assert c_pa.patch(f"/api/admin/jobs/{job_e1['id']}/moderate", json={'action': 'restore', 'reason': 'Site verified'}, headers=pa_headers).status_code == 200
        assert any(j['id'] == job_e1['id'] for j in c_w2.get('/api/jobs', headers=w2_headers).get_json())

        # Account suspension & restoration (immediate token revocation + login block + restore)
        assert c_pa.patch(f"/api/admin/accounts/worker/{w1['id']}", json={'action': 'suspend'}, headers=pa_headers).status_code == 400
        assert c_pa.patch(f"/api/admin/accounts/worker/{w1['id']}", json={
            'action': 'suspend', 'reason': 'Policy violation review'
        }, headers=pa_headers).status_code == 200
        assert c_w1.get('/api/complaints', headers=w1_headers).status_code in (401, 403)  # session revoked immediately upon suspension
        c_w_susp = app.test_client()
        w_susp_csrf = c_w_susp.get('/api/auth/csrf-token').get_json()['csrf_token']
        assert c_w_susp.post('/api/auth/send-otp', json={'mobile': '9888877777', 'purpose': 'auth'}, headers={'X-CSRF-Token': w_susp_csrf}).status_code == 200
        w1_susp_otp = captured_sms['9888877777']
        w_susp_v = c_w_susp.post('/api/auth/verify-otp', json={'mobile': '9888877777', 'otp': w1_susp_otp, 'role': 'worker'}, headers={'X-CSRF-Token': w_susp_csrf})
        assert w_susp_v.status_code == 403 and w_susp_v.get_json().get('suspended') is True

        assert c_pa.patch(f"/api/admin/accounts/employer/{emp2_data['id']}", json={
            'action': 'suspend', 'reason': 'Pending compliance audit'
        }, headers=pa_headers).status_code == 200
        assert c_emp2.get('/api/employer/applications', headers=emp2_headers).status_code in (401, 403)
        emp_susp_l = app.test_client().post('/api/auth/admin/login', json={'mobile': '9888811111', 'password': 'EmpTwoPassword1'})
        assert emp_susp_l.status_code == 403 and emp_susp_l.get_json().get('suspended') is True

        # Restore suspended accounts & verify access resumes
        assert c_pa.patch(f"/api/admin/accounts/worker/{w1['id']}", json={'action': 'restore', 'reason': 'Cleared'}, headers=pa_headers).status_code == 200
        assert c_pa.patch(f"/api/admin/accounts/employer/{emp2_data['id']}", json={'action': 'restore', 'reason': 'Cleared'}, headers=pa_headers).status_code == 200
        emp2_relogin = app.test_client().post('/api/auth/admin/login', json={'mobile': '9888811111', 'password': 'EmpTwoPassword1'})
        assert emp2_relogin.status_code == 200

        # Verify Admin Audit Logs captured all governance actions
        audit_logs = c_pa.get('/api/admin/audit-logs?limit=50', headers=pa_headers).get_json()
        logged_actions = {l['action'] for l in audit_logs}
        for req_act in ('complaint_under_review', 'complaint_resolved', 'job_suspend', 'job_restore', 'account_suspend', 'account_restore', 'verification_verified', 'review_hide'):
            assert req_act in logged_actions, f"Missing audit log action: {req_act}"
        print("✓ Stage 4 Complaints, Private Evidence, Account/Job Suspension & Restoration, and Audit Logs passed")

        # Concurrent DB read/write stability check
        from concurrent.futures import ThreadPoolExecutor
        def _concurrent_op(idx):
            database.create_notification('worker', w2['id'], f"Conc {idx}", 'Concurrent check', dedup_key=f"conc:{idx}")
            return len(database.get_jobs(status='open'))
        with ThreadPoolExecutor(max_workers=6) as pool:
            conc_counts = list(pool.map(_concurrent_op, range(8)))
        assert all(c >= 1 for c in conc_counts)

        # Platform Admin backup API & production demo seed block
        os.environ['BACKUP_DIR'] = _tmp_dir
        pa_bkp = c_pa.post('/api/platform-admin/backup', headers=pa_headers)
        assert pa_bkp.status_code == 200 and pa_bkp.get_json()['success'] is True and pa_bkp.get_json()['counts']['workers'] >= 3
        assert c_emp1.post('/api/platform-admin/backup', headers=emp1_headers).status_code == 403

        # Confirm seed_data is completely removed and restarts never create demo records
        assert not hasattr(database, 'seed_data'), "Demo seed_data function must be completely removed"
        os.environ['FLASK_ENV'] = 'production'
        database.init_db()
        assert database.get_employer_by_mobile('9876543210')['id'] != 'ADM-001'
        os.environ.pop('FLASK_ENV', None)
        print("✓ Stage 2 Wages, Razorpay Sandbox Verification, Webhooks, Duplicate Prevention, Scoped Broadcast & Production Checks passed")

        # Logout revokes session
        assert c_emp1.post('/api/auth/logout', headers=emp1_headers).status_code == 200
        assert c_emp1.post('/api/jobs', json={'work_type': 'Plumbing', 'site_address': 'Hyd'}, headers=emp1_headers).status_code == 401

        # Expired session check
        exp_sess = database.create_session('worker', w2['id'], mobile='9777766666', ttl_hours=-1)
        assert c_pa.get('/api/auth/session', headers={'Authorization': f"Bearer {exp_sess['token']}"}).get_json()['authenticated'] is False
        print("✓ Platform Admin isolation, session logout revocation & expiry enforcement passed")

        # 11. Backup, Restore, Empty Reset, Restart Non-Reseed, One-Time Admin Setup & Legacy Migration
        backup_json = os.path.join(_tmp_dir, 'sec_backup.json')
        assert database.export_backup(backup_json)['success'] is True
        database.clear_all_data(keep_admins=False)
        assert len(database.get_workers()) == 0
        # Restart init_db() after reset must leave every table at 0 rows (no demo seeding)
        database.init_db()
        empty_counts = database.get_table_counts()
        for tbl_name, cnt in empty_counts.items():
            if tbl_name != 'schema_migrations':
                assert cnt == 0, f"Expected 0 rows in {tbl_name} after reset+init_db, got {cnt}"
        empty_stats = app.test_client().get('/api/stats').get_json()
        assert empty_stats['total_workers'] == 0 and empty_stats['active_jobs'] == 0 and empty_stats['avg_daily_wage'] == 0

        # One-time initial Platform Admin setup locks permanently after first admin created
        c_setup = app.test_client()
        os.environ['ADMIN_SETUP_TOKEN'] = 'OneTimeSetupSecretToken123456'
        assert c_setup.get('/api/platform-admin/setup').get_json()['web_setup_enabled'] is True
        assert c_setup.post('/api/platform-admin/setup', json={'name': 'Bad', 'mobile': '9111199999', 'password': 'StrongPassword1'}).status_code == 403
        assert c_setup.post('/api/platform-admin/setup', json={'name': 'First Admin', 'mobile': '9111199999', 'password': 'weak'}, headers={'X-Admin-Setup-Token': 'OneTimeSetupSecretToken123456'}).status_code == 400
        ok_setup = c_setup.post('/api/platform-admin/setup', json={'name': 'First Admin', 'mobile': '9111199999', 'password': 'FreshPlatformAdmin9'}, headers={'X-Admin-Setup-Token': 'OneTimeSetupSecretToken123456'})
        assert ok_setup.status_code == 201
        assert c_setup.post('/api/platform-admin/setup', json={'name': 'Second', 'mobile': '9111199998', 'password': 'FreshPlatformAdmin9'}, headers={'X-Admin-Setup-Token': 'OneTimeSetupSecretToken123456'}).status_code == 403
        os.environ.pop('ADMIN_SETUP_TOKEN', None)

        database.clear_all_data(keep_admins=False)
        assert database.restore_backup(backup_json)['success'] is True
        assert len(database.get_workers()) == 3
        print("✓ Backup & Restore round-trip, zero-seed restart & one-time admin setup lock passed")

        run_unconfigured_provider_tests(orig_send_real_otp)
        run_integration_config_tests()

        run_legacy_migration_test()

        print("\nALL WORKER, EMPLOYER, ADMIN, CHAT, ATTENDANCE, STAGE 2 WAGES/PAYMENTS, STAGE 3 REVIEWS/VERIFICATION, STAGE 4 COMPLAINTS/MODERATION, ONE-TIME ADMIN & DB TESTS PASSED! 🎉")
    finally:
        sms_service.send_real_otp = orig_send_real_otp
        shutil.rmtree(_tmp_dir, ignore_errors=True)


def run_unconfigured_provider_tests(orig_send_real_otp):
    """Verify production boot and explicit fallback errors when optional 3rd-party API keys are absent."""
    optional_keys = (
        'BREVO_API_KEY', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY',
        'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER',
        'TWILIO_FROM_NUMBER', 'TWILIO_WHATSAPP_NUMBER',
        'WHATSAPP_CLOUD_API_TOKEN', 'WHATSAPP_PHONE_NUMBER_ID',
        'SMTP_HOST', 'SMTP_USER', 'SMTP_PASS',
        'RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET',
        'GOOGLE_MAPS_API_KEY', 'GEOCODING_API_KEY', 'OPENCAGE_API_KEY',
        'LOCATIONIQ_API_KEY', 'GEOCODING_NOMINATIM_ENABLED',
        'SMS_NOTIFICATIONS_ENABLED', 'WHATSAPP_NOTIFICATIONS_ENABLED',
    )
    saved_env = {k: os.environ.get(k) for k in optional_keys + ('PAYMENT_ALLOW_LIVE',)}
    orig_env_path = sms_service.ENV_PATH
    orig_db_env_path = database.ENV_PATH
    orig_is_prod = app_module.IS_PRODUCTION
    curr_send_fn = sms_service.send_real_otp
    try:
        for k in optional_keys:
            os.environ.pop(k, None)
        os.environ['PAYMENT_ALLOW_LIVE'] = 'false'
        fake_env = os.path.join(_tmp_dir, 'nonexistent_test.env')
        sms_service.ENV_PATH = fake_env
        database.ENV_PATH = fake_env
        sms_service.send_real_otp = orig_send_real_otp
        app_module.IS_PRODUCTION = True

        c_anon = app.test_client()
        health_res = c_anon.get('/api/health')
        assert health_res.status_code == 200
        h = health_res.get_json()
        assert h['status'] == 'ok' and h['environment'] == 'production'
        p = h['providers']
        assert p['sms_otp_configured'] is False
        assert p['email_configured'] is False
        assert p['sms_alerts_enabled'] is False
        assert p['whatsapp_configured'] is False
        assert p['whatsapp_alerts_enabled'] is False
        assert p['geocoding_external'] is False
        assert p['geocoding_fallback_ready'] is True
        assert p['payment_gateway_configured'] is False
        assert p['payment_gateway_mode'] == 'unconfigured'
        assert p['payment_allow_live'] is False

        ready_res = c_anon.get('/api/readyz')
        assert ready_res.status_code == 200 and ready_res.get_json()['ready'] is True

        # Production OTP & Forgot-Password must refuse to pretend SMS was sent when unconfigured
        database.reset_rate_limit('send_otp:mob:9899001122')
        database.reset_rate_limit('send_otp:ip:127.0.0.1')
        database.reset_rate_limit('pwd_reset:mob:9899001122')
        csrf_tok = c_anon.get('/api/auth/csrf-token').get_json()['csrf_token']
        otp_res = c_anon.post('/api/auth/send-otp', json={'mobile': '9899001122', 'purpose': 'auth'}, headers={'X-CSRF-Token': csrf_tok})
        assert otp_res.status_code == 503
        otp_body = otp_res.get_json()
        assert otp_body['real_sms_sent'] is False and otp_body['provider'] == 'none' and otp_body.get('error')

        fp_res = c_anon.post('/api/auth/forgot-password/request', json={'mobile': '9899001122', 'role': 'employer'}, headers={'X-CSRF-Token': csrf_tok})
        assert fp_res.status_code == 503
        fp_body = fp_res.get_json()
        assert fp_body['real_sms_sent'] is False and fp_body['service_unavailable'] is True

        # Fresh employer + worker + completed job + wage for unconfigured gateway & geocoding fallback checks
        emp_u = database.create_employer('Unconf Employer', '9899002233', 'StrongUnconf9', company='Graceful Build', phone_verified=True)
        emp_sess = database.create_session('employer', emp_u['id'], mobile='9899002233')
        emp_hdr = {'Authorization': f"Bearer {emp_sess['token']}"}

        wrk_u = database.create_worker({
            'name': 'Unconf Worker', 'mobile': '9899003344',
            'primary_category': 'Masonry', 'pincode': '500032', 'phone_verified': True
        })
        job_u = database.create_job({
            'work_type': 'Masonry', 'job_title': 'Fallback Site', 'worker_count': 1,
            'work_date': '2026-06-15', 'daily_wage': 700, 'site_address': 'Gachibowli, Hyderabad',
            'pincode': '500032', 'employer_id': emp_u['id']
        })
        database.apply_for_job(job_u['id'], wrk_u['id'], 1.0)
        database.confirm_worker(job_u['id'], wrk_u['id'], actor_role='employer', actor_id=emp_u['id'], agreed_daily_wage=700)
        wage_u = database.create_wage_record(
            job_id=job_u['id'], worker_id=wrk_u['id'], work_date='2026-06-15',
            daily_wage=700, days_worked=1, employer_id=emp_u['id'], approval_status='Approved', work_completed=True
        )

        # Provider status & geocoding fallback without external API keys
        prov_res = c_anon.get('/api/location/providers', headers=emp_hdr)
        assert prov_res.status_code == 200
        prov = prov_res.get_json()
        assert prov['geocoding']['google_maps'] is False and prov['notifications']['sms_configured'] is False
        assert prov['payment']['configured'] is False and prov['payment']['mode'] == 'unconfigured'

        geo_pin = c_anon.post('/api/location/geocode', json={'pincode': '500032'}, headers=emp_hdr)
        assert geo_pin.status_code == 200 and geo_pin.get_json()['found'] is True
        assert geo_pin.get_json()['provider'] == 'gazetteer_pincode'

        geo_unk = c_anon.post('/api/location/geocode', json={'address': 'Nowhere Unknown Colony ZZZ'}, headers=emp_hdr)
        assert geo_unk.status_code == 200 and geo_unk.get_json()['found'] is False and geo_unk.get_json()['provider'] == 'none'

        # Payment initiation without gateway keys records Pending cleanly (never Paid) + explicit gateway_error
        pay_u = c_anon.post('/api/payments/initiate', json={'wage_id': wage_u['id']}, headers=emp_hdr)
        assert pay_u.status_code == 201
        pj = pay_u.get_json()
        assert pj['payment']['status'] == 'Pending'
        assert pj['order'] is None
        assert pj['gateway']['configured'] is False and pj['gateway']['mode'] == 'unconfigured'
        assert pj.get('gateway_error')

        # Live keys blocked safely when PAYMENT_ALLOW_LIVE=false
        os.environ['RAZORPAY_KEY_ID'] = 'rzp_live_blocked_dummy'
        os.environ['RAZORPAY_KEY_SECRET'] = 'dummy_secret_value'
        os.environ['PAYMENT_ALLOW_LIVE'] = 'false'
        cfg_blocked = c_anon.get('/api/payments/config', headers=emp_hdr).get_json()
        assert cfg_blocked['mode'] == 'live_blocked' and cfg_blocked['key_id'] == ''
        assert cfg_blocked['real_money_blocked'] is True and 'PAYMENT_ALLOW_LIVE' in (cfg_blocked.get('error') or '')

        wage_u2 = database.create_wage_record(
            job_id=job_u['id'], worker_id=wrk_u['id'], work_date='2026-06-16',
            daily_wage=700, days_worked=1, employer_id=emp_u['id'], approval_status='Approved', work_completed=True
        )
        pay_blk = c_anon.post('/api/payments/initiate', json={'wage_id': wage_u2['id']}, headers=emp_hdr)
        assert pay_blk.status_code == 201
        pbj = pay_blk.get_json()
        assert pbj['payment']['status'] == 'Pending' and pbj['order'] is None
        assert pbj['gateway']['mode'] == 'live_blocked' and 'PAYMENT_ALLOW_LIVE' in (pbj.get('gateway_error') or '')
        print("✓ Unconfigured 3rd-party provider boot, 503 SMS/OTP fail-closed, geocoding fallback & payment live-block passed")
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sms_service.ENV_PATH = orig_env_path
        database.ENV_PATH = orig_db_env_path
        sms_service.send_real_otp = curr_send_fn
        app_module.IS_PRODUCTION = orig_is_prod


def run_integration_config_tests():
    """Verify 5-integration configuration states (Not Configured / Untested / Connected / Error), RBAC, real probe & secret redaction."""
    import integration_service
    import urllib.request

    keys_to_save = (
        'BREVO_API_KEY', 'BREVO_SENDER_EMAIL', 'FAST2SMS_API_KEY', 'TWOFACTOR_API_KEY',
        'TWILIO_ACCOUNT_SID', 'TWILIO_AUTH_TOKEN', 'TWILIO_PHONE_NUMBER', 'TWILIO_FROM_NUMBER',
        'RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET', 'PAYMENT_ALLOW_LIVE',
        'GOOGLE_MAPS_API_KEY', 'GEOCODING_API_KEY', 'OPENCAGE_API_KEY', 'LOCATIONIQ_API_KEY',
        'GEOCODING_NOMINATIM_ENABLED', 'EMAIL_NOTIFICATIONS_ENABLED',
        'SMTP_HOST', 'SMTP_PORT', 'SMTP_USER', 'SMTP_PASS', 'SMTP_FROM_EMAIL',
        'PRIVATE_UPLOAD_DIR', 'RENDER', 'RENDER_EXTERNAL_URL',
    )
    saved = {k: os.environ.get(k) for k in keys_to_save}
    orig_env_path = sms_service.ENV_PATH
    orig_db_env_path = database.ENV_PATH
    orig_urlopen = urllib.request.urlopen
    try:
        for k in keys_to_save:
            os.environ.pop(k, None)
        os.environ['PAYMENT_ALLOW_LIVE'] = 'false'
        os.environ['PRIVATE_UPLOAD_DIR'] = os.path.join(_tmp_dir, 'priv_docs')
        fake_env = os.path.join(_tmp_dir, 'nonexistent_integ.env')
        sms_service.ENV_PATH = fake_env
        database.ENV_PATH = fake_env
        integration_service.clear_verification_cache()

        pa_u = database.create_platform_admin('Integ Admin', '9899112233', 'StrongIntegAdm9')
        pa_sess = database.create_session('platform_admin', pa_u['id'], mobile='9899112233')
        pa_hdr = {'Authorization': f"Bearer {pa_sess['token']}"}

        emp_u = database.create_employer('Integ Emp', '9899112244', 'StrongIntegEmp9', phone_verified=True)
        emp_hdr = {'Authorization': f"Bearer {database.create_session('employer', emp_u['id'])['token']}"}
        wrk_u = database.create_worker({'name': 'Integ Wrk', 'mobile': '9899112255', 'primary_category': 'Masonry'})
        wrk_hdr = {'Authorization': f"Bearer {database.create_session('worker', wrk_u['id'])['token']}"}

        c = app.test_client()
        # RBAC protection: unauthenticated / worker / employer blocked
        assert c.get('/api/platform-admin/integrations').status_code == 401
        assert c.get('/api/platform-admin/integrations', headers=wrk_hdr).status_code == 403
        assert c.post('/api/platform-admin/integrations/test', json={'integration': 'all'}, headers=emp_hdr).status_code == 403

        # 1) Unconfigured external APIs must report Not Configured and remain non-operational even after test
        st0 = c.get('/api/platform-admin/integrations', headers=pa_hdr).get_json()['integrations']
        by_id = {x['id']: x for x in st0}
        for ext_id in ('sms_otp', 'payment_gateway', 'maps_location', 'email_notifications'):
            assert by_id[ext_id]['status'] == 'Not Configured' and by_id[ext_id]['operational'] is False
        assert by_id['document_storage']['status'] == 'Configured (Not Tested)' and by_id['document_storage']['operational'] is False

        test_unconf = c.post('/api/platform-admin/integrations/test', json={'integration': 'all'}, headers=pa_hdr)
        assert test_unconf.status_code == 200
        by_id_after = {x['id']: x for x in test_unconf.get_json()['integrations']}
        for ext_id in ('sms_otp', 'payment_gateway', 'maps_location', 'email_notifications'):
            assert by_id_after[ext_id]['status'] == 'Not Configured' and by_id_after[ext_id]['operational'] is False
        # Document storage passed real write/read/delete probe cleanly
        assert by_id_after['document_storage']['status'] == 'Connected' and by_id_after['document_storage']['operational'] is True

        # 2) Public folder PRIVATE_UPLOAD_DIR -> Error state
        os.environ['PRIVATE_UPLOAD_DIR'] = os.path.join(os.getcwd(), 'static', 'unsafe_uploads')
        st_bad_dir = {x['id']: x for x in c.get('/api/platform-admin/integrations', headers=pa_hdr).get_json()['integrations']}
        assert st_bad_dir['document_storage']['status'] == 'Error' and st_bad_dir['document_storage']['operational'] is False
        os.environ['PRIVATE_UPLOAD_DIR'] = os.path.join(_tmp_dir, 'priv_docs')

        # 3) Partial/Live-blocked Razorpay -> Error state
        os.environ['RAZORPAY_KEY_ID'] = 'rzp_test_partial_only'
        st_part = {x['id']: x for x in c.get('/api/platform-admin/integrations', headers=pa_hdr).get_json()['integrations']}
        assert st_part['payment_gateway']['status'] == 'Error'

        # 4) Credentials present -> Configured (Not Tested), NEVER operational until live probe succeeds
        sec_brevo = 'brevo_super_secret_token_88888'
        sec_rzp = 'rzp_super_secret_key_88888'
        sec_maps = 'AIzaSyFakeMapsSecretKey88888'
        os.environ['BREVO_API_KEY'] = sec_brevo
        os.environ['BREVO_SENDER_EMAIL'] = 'alerts@example.com'
        os.environ['RAZORPAY_KEY_ID'] = 'rzp_test_valid_id'
        os.environ['RAZORPAY_KEY_SECRET'] = sec_rzp
        os.environ['GOOGLE_MAPS_API_KEY'] = sec_maps
        integration_service.clear_verification_cache()

        st_untested = {x['id']: x for x in c.get('/api/platform-admin/integrations', headers=pa_hdr).get_json()['integrations']}
        for k_id in ('sms_otp', 'payment_gateway', 'maps_location', 'email_notifications'):
            assert st_untested[k_id]['status'] == 'Configured (Not Tested)' and st_untested[k_id]['operational'] is False
            raw_dump = str(st_untested[k_id])
            assert sec_brevo not in raw_dump and sec_rzp not in raw_dump and sec_maps not in raw_dump

        # 5) Mock failing HTTP responses -> Error state + secrets redacted
        def _mock_fail_urlopen(req, timeout=10):
            raise RuntimeError(f"Auth denied for key={sec_maps} Authorization: Bearer {sec_brevo} {sec_rzp}")

        urllib.request.urlopen = _mock_fail_urlopen
        res_fail = c.post('/api/platform-admin/integrations/test', json={'integration': 'all'}, headers=pa_hdr).get_json()
        res_fail_str = str(res_fail)
        assert sec_brevo not in res_fail_str and sec_rzp not in res_fail_str and sec_maps not in res_fail_str
        by_fail = {x['id']: x for x in res_fail['integrations']}
        for k_id in ('sms_otp', 'payment_gateway', 'maps_location', 'email_notifications'):
            assert by_fail[k_id]['status'] == 'Error' and by_fail[k_id]['operational'] is False

        # 6) Mock valid HTTP 200 responses -> Connected + fingerprint invalidation on key rotation
        class _FakeResp:
            def __init__(self, payload, status=200):
                self._data = json.dumps(payload).encode('utf-8')
                self.status = status
            def read(self):
                return self._data
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        import json
        def _mock_ok_urlopen(req, timeout=10):
            u = req.full_url if hasattr(req, 'full_url') else str(req)
            if 'maps.googleapis.com' in u:
                return _FakeResp({'status': 'OK', 'results': [{'formatted_address': 'Hyderabad, Telangana, India', 'geometry': {'location': {'lat': 17.385, 'lng': 78.4867}}}]})
            if 'api.razorpay.com' in u:
                return _FakeResp({'entity': 'collection', 'count': 0, 'items': []})
            if 'api.brevo.com' in u:
                return _FakeResp({'email': 'alerts@example.com'})
            raise AssertionError(f"Unexpected external URL in test: {u}")

        urllib.request.urlopen = _mock_ok_urlopen
        res_ok = c.post('/api/platform-admin/integrations/test', json={'integration': 'all'}, headers=pa_hdr).get_json()
        by_ok = {x['id']: x for x in res_ok['integrations']}
        for k_id in ('sms_otp', 'payment_gateway', 'maps_location', 'email_notifications', 'document_storage'):
            assert by_ok[k_id]['status'] == 'Connected' and by_ok[k_id]['operational'] is True

        # /api/health reflects verified Connected state without exposing secrets
        h_ok = c.get('/api/health').get_json()['integrations']
        assert h_ok['payment_gateway']['status'] == 'Connected' and h_ok['payment_gateway']['operational'] is True
        assert sec_rzp not in str(h_ok) and sec_brevo not in str(h_ok)

        # Rotating GOOGLE_MAPS_API_KEY resets maps_location from Connected back to Configured (Not Tested)
        os.environ['GOOGLE_MAPS_API_KEY'] = 'AIzaSyRotatedKey999999999'
        st_rot = {x['id']: x for x in c.get('/api/platform-admin/integrations', headers=pa_hdr).get_json()['integrations']}
        assert st_rot['maps_location']['status'] == 'Configured (Not Tested)' and st_rot['maps_location']['operational'] is False
        print("✓ External API Integration config states, RBAC, real probes, fingerprint invalidation & secret redaction passed")
    finally:
        urllib.request.urlopen = orig_urlopen
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sms_service.ENV_PATH = orig_env_path
        database.ENV_PATH = orig_db_env_path
        integration_service.clear_verification_cache()


if __name__ == '__main__':
    run_tests()
