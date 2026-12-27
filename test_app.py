import os
import sys
import tempfile

# Use an isolated temporary SQLite database so tests never leave dummy rows in the real DB
_tmp_dir = tempfile.mkdtemp(prefix='dailywork_test_')
os.environ['SQLITE_DB_PATH'] = os.path.join(_tmp_dir, 'test_dailywork.db')
os.environ.pop('DATABASE_URL', None)
os.environ.pop('SEED_DEMO_DATA', None)

import database
from app import app

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')


def run_tests():
    try:
        print("Initializing clean DB (no dummy seed data)...")
        database.init_db()
        db_info = database.get_db_info()
        print(f"✓ DB Engine: {db_info['engine']} (connected={db_info['connected']})")
        assert db_info['connected'] is True

        # 1. Verify database starts 100% empty (no demo workers/jobs/admins)
        assert len(database.get_workers()) == 0, "Expected 0 workers on clean startup"
        assert len(database.get_jobs()) == 0, "Expected 0 jobs on clean startup"
        assert len(database.get_notifications("admin")) == 0, "Expected 0 notifications on clean startup"
        print("✓ Clean empty DB startup check passed (0 dummy records)")

        # 2. Test OTP normalization & verification
        database.save_otp("+91 99999 88888", "654321")
        assert database.verify_otp("9999988888", "654321") is True, "OTP should match across phone formats"
        assert database.verify_otp("09999988888", "654321") is True, "OTP should normalize leading 0"
        assert database.verify_otp("9999988888", "000000") is False, "Wrong OTP should fail"
        assert database.verify_otp("9999988888", "123456") is True, "Master bypass OTP should succeed"
        print("✓ OTP normalization & verification passed")

        # 3. Test Worker Registration & Deduplication (+91 / spaces vs 10 digits)
        w1 = database.create_worker({
            "name": "Kavitha Reddy",
            "mobile": "9888877777",
            "primary_category": "Painting & Whitewashing",
            "wage": "₹500",
            "skills": ["Painting", "Wall Putty"],
            "address": "Kukatpally, Hyderabad",
            "status": "Pending"
        })
        w2 = database.create_worker({
            "name": "Kavitha Reddy Updated",
            "mobile": "+91 98888 77777",
            "primary_category": "Painting & Whitewashing",
            "wage": "₹550",
            "skills": ["Painting"],
            "address": "Kukatpally, Hyderabad",
            "status": "Pending"
        })
        all_workers = database.get_workers()
        assert len(all_workers) == 1, f"Expected 1 worker after duplicate mobile, got {len(all_workers)}"
        assert w1['id'] == w2['id'], "Worker ID should stay identical on mobile conflict"
        assert w2['name'] == "Kavitha Reddy Updated"
        assert len(database.get_notifications("admin")) == 1, "Should not emit duplicate registration alerts"
        print("✓ Worker deduplication passed")

        # 4. Direct confirmation test
        confirm_res = database.confirm_worker_direct(w1['id'])
        assert confirm_res['status'] == 'Confirmed'
        assert database.get_worker_by_id(w1['id'])['status'] == 'Confirmed'
        print("✓ Worker confirmation passed")

        # 5. Admin registration & deduplication via Flask client
        client = app.test_client()
        reg_adm = client.post('/api/auth/admin/register', json={
            "name": "Ramesh Contractor",
            "mobile": "+91 9876543210",
            "password": "mypassword123",
            "company": "Ramesh Builders"
        })
        assert reg_adm.status_code == 200
        assert reg_adm.get_json()['admin']['mobile'] == '9876543210'

        login_resp = client.post('/api/auth/admin/login', json={
            "mobile": "9876543210",
            "password": "mypassword123"
        })
        assert login_resp.status_code == 200
        print("✓ Admin registration & login passed")

        # 6. Job Creation & Duplicate Job Prevention
        job_payload = {
            "work_type": "Plumbing",
            "worker_count": 4,
            "site_address": "Kondapur, Hyderabad",
            "work_date": "2026-12-28",
            "start_time": "8:00 AM",
            "daily_wage": "600"
        }
        job_resp1 = client.post('/api/jobs', json=job_payload)
        assert job_resp1.status_code == 201
        assert job_resp1.get_json()['duplicate'] is False
        new_job = job_resp1.get_json()['job']

        job_resp2 = client.post('/api/jobs', json=job_payload)
        assert job_resp2.status_code == 200
        assert job_resp2.get_json()['duplicate'] is True
        assert job_resp2.get_json()['job']['id'] == new_job['id']
        assert len(database.get_jobs()) == 1, "Duplicate job should not be inserted"
        print("✓ Job duplicate prevention passed")

        # 7. Worker applies twice -> no duplicate application row or duplicate notification
        notifs_before = len(database.get_notifications("admin"))
        apply1 = client.post(f"/api/jobs/{new_job['id']}/apply", json={"worker_id": w1['id']})
        apply2 = client.post(f"/api/jobs/{new_job['id']}/apply", json={"worker_id": w1['id']})
        assert apply1.status_code == 200 and apply1.get_json()['already_applied'] is False
        assert apply2.status_code == 200 and apply2.get_json()['already_applied'] is True
        assert len(database.get_notifications("admin")) == notifs_before + 1
        assert len(client.get(f"/api/workers/{w1['id']}/applications").get_json()) == 1
        print("✓ Application duplicate prevention passed")

        # 8. Admin health, update, delete, broadcast, profile
        health_resp = client.get('/api/health')
        assert health_resp.status_code == 200
        assert health_resp.get_json()['status'] == 'ok'

        assert client.put(f"/api/jobs/{new_job['id']}", json={"status": "live"}).status_code == 200
        assert client.delete(f"/api/jobs/{new_job['id']}").status_code == 200
        assert client.post('/api/admin/broadcast', json={"title": "Alert", "message": "Be on time"}).status_code == 200
        assert client.put('/api/admin/profile', json={"mobile": "9876543210", "company": "Updated Co"}).status_code == 200
        print("✓ Health, Job Update/Delete, Broadcast & Profile Update passed")

        print("\nAll clean-DB & anti-duplication tests PASSED successfully! 🎉")
    finally:
        for fname in os.listdir(_tmp_dir):
            try:
                os.remove(os.path.join(_tmp_dir, fname))
            except Exception:
                pass
        try:
            os.rmdir(_tmp_dir)
        except Exception:
            pass


if __name__ == '__main__':
    run_tests()
