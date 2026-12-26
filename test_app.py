import sys
import database
from app import app

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')


def run_tests():
    print("Initializing DB...")
    database.init_db()
    db_info = database.get_db_info()
    print(f"✓ DB Engine: {db_info['engine']} (connected={db_info['connected']})")
    assert db_info['connected'] is True

    # 1. Check initial workers
    workers = database.get_workers()
    print(f"Initial workers count: {len(workers)}")
    assert len(workers) >= 7, "Expected at least 7 seeded workers"

    # 2. Check initial jobs
    jobs = database.get_jobs()
    print(f"Initial jobs count: {len(jobs)}")
    assert len(jobs) >= 3, "Expected at least 3 seeded jobs"

    # 3. Test OTP logic
    database.save_otp("9999988888", "654321")
    assert database.verify_otp("9999988888", "654321") is True, "OTP verification should succeed"
    assert database.verify_otp("9999988888", "000000") is False, "Wrong OTP should fail"
    assert database.verify_otp("9999988888", "123456") is True, "Master bypass OTP should succeed"
    print("✓ OTP verification test passed")

    # 4. Test Worker Registration & Search & Direct Confirmation
    new_worker = database.create_worker({
        "name": "Kavitha Reddy",
        "mobile": "9888877777",
        "primary_category": "Painting & Whitewashing",
        "wage": "₹500",
        "skills": ["Painting", "Wall Putty"],
        "address": "Kukatpally, Hyderabad",
        "status": "Pending"
    })
    print(f"✓ Worker Registered: {new_worker['id']} - {new_worker['name']}")
    assert new_worker['name'] == "Kavitha Reddy"

    confirm_res = database.confirm_worker_direct(new_worker['id'])
    assert confirm_res['status'] == 'Confirmed'
    refetched = database.get_worker_by_id(new_worker['id'])
    assert refetched['status'] == 'Confirmed'
    print("✓ Worker Direct Confirmation test passed")

    # 5. Check Admin & Profile Update
    admin = database.get_admin_by_mobile("9876543210")
    print(f"✓ Admin Found: {admin['name']} - {admin['company']}")
    assert admin is not None
    assert admin['name'] == "Suresh Kumar"

    # 6. Check Notifications
    notifs = database.get_notifications("admin")
    print(f"✓ Admin Notifications count: {len(notifs)}")
    assert len(notifs) >= 1

    # 7. Test Job Creation, Application, Update, and Delete via Flask test client
    client = app.test_client()

    health_resp = client.get('/api/health')
    assert health_resp.status_code == 200
    assert health_resp.get_json()['status'] == 'ok'
    print("✓ /api/health endpoint passed")

    job_resp = client.post('/api/jobs', json={
        "work_type": "Plumbing",
        "worker_count": 4,
        "site_address": "Kondapur, Hyderabad",
        "work_date": "2026-12-10",
        "daily_wage": "600"
    })
    assert job_resp.status_code == 201
    new_job = job_resp.get_json()['job']
    print(f"✓ Job Created: {new_job['id']} - {new_job['work_type']}")

    # Worker applies to job
    apply_resp = client.post(f"/api/jobs/{new_job['id']}/apply", json={"worker_id": new_worker['id']})
    assert apply_resp.status_code == 200
    assert apply_resp.get_json()['success'] is True

    # Worker applications list includes new job
    apps_resp = client.get(f"/api/workers/{new_worker['id']}/applications")
    assert apps_resp.status_code == 200
    assert any(a['job_id'] == new_job['id'] for a in apps_resp.get_json())
    print("✓ Worker Application & History endpoints passed")

    # Admin toggles job status to live, then deletes test job
    upd_resp = client.put(f"/api/jobs/{new_job['id']}", json={"status": "live"})
    assert upd_resp.status_code == 200
    assert upd_resp.get_json()['job']['status'] == 'live'

    del_resp = client.delete(f"/api/jobs/{new_job['id']}")
    assert del_resp.status_code == 200
    print("✓ Job Status Update & Delete endpoints passed")

    # Admin broadcast endpoint
    b_resp = client.post('/api/admin/broadcast', json={
        "title": "Test Shift Broadcast",
        "message": "Report at 8:00 AM"
    })
    assert b_resp.status_code == 200
    assert b_resp.get_json()['success'] is True
    print("✓ Admin Broadcast endpoint passed")

    # Admin profile endpoint
    p_resp = client.put('/api/admin/profile', json={
        "mobile": "9876543210",
        "name": "Suresh Kumar",
        "company": "SK Constructions Pvt Ltd",
        "gst": "36AAAAA0000A1Z5"
    })
    assert p_resp.status_code == 200
    assert p_resp.get_json()['success'] is True
    print("✓ Admin Profile Update endpoint passed")

    print("\nAll backend database, Admin Portal & Worker Portal tests PASSED successfully! 🎉")


if __name__ == '__main__':
    run_tests()
