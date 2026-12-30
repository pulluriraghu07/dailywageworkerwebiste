# Labour Link – Smart Employment System for Daily Wage Workers

A production-ready full-stack web application connecting daily wage workers with local contractors & employers, featuring real-time cloud **PostgreSQL** persistence, **Brevo OTP** delivery, real-time cross-device synchronization, **8 Indian languages**, Text-to-Speech (**TTS**), and Speech-to-Text (**STT**) voice dictation.

---

## 🌟 Key Features

1. **Gateway Role Selector ("Who are you?")**:
   - Landing role switcher between **Worker Portal** and **Employer / Admin Portal**.
   - Universal 8-language selector active immediately from the gateway.
   - Quick **"Switch Role"** and **"Log Out"** navigation buttons.

2. **Real-Time Mobile OTP Verification (SMS Providers)**:
   - Supports **Brevo (`BREVO_API_KEY`)** Transactional SMS & Email OTP, plus Fast2SMS, 2Factor.in, and Twilio.
   - Normalizes phone formats (`+91`, spaces, leading `0`) to prevent duplicate accounts.
   - Cryptographically random OTPs stored hashed with expiry, rate limiting, and max retry enforcement (never returned in API responses).

3. **Cloud Database Persistence & Backups (`PostgreSQL` + `SQLite`)**:
   - Automatically connects to **PostgreSQL** (Render PostgreSQL / Neon / Supabase) via pure-Python `pg8000` when `DATABASE_URL` is configured, and falls back to WAL-mode SQLite (`dailywork.db`) for isolated local development/testing.
   - Starts completely clean with zero seeded/demo records on startup (`seed_data` removed).
   - Supports versioned schema migrations (`v1`–`v11`), atomic backup/restore (`python database.py --backup` / `POST /api/platform-admin/backup`), safe database reset (`python database.py --reset-data --yes-reset-all-data`), and duplicate prevention.

4. **Multilingual Support Across 8 Languages**:
   - English (`en`), Hindi (`hi`), Telugu (`te`), Tamil (`ta`), Kannada (`kn`), Urdu (`ur`), Bengali (`bn`), and Marathi (`mr`).
   - All labels, trade categories, placeholders, review grids, and dialogs adapt dynamically.

5. **Speech Accessibility Engine**:
   - **Text-To-Speech (`🔊`)**: Speaks form labels and prompts in regional Indian accents (`hi-IN`, `te-IN`, `ta-IN`, etc.).
   - **Speech-To-Text (`🎤`)**: Voice dictation inside text fields for workers who prefer speaking over typing.
   - **WebAudio Chime**: Alerts admins/workers cleanly when live updates arrive, degrading gracefully when speech APIs are unsupported.

6. **Worker Portal, Location Matching & Digital Attendance**:
   - **5-Step Registration & Profile**: Personal Info, Skills & Wages, Experience & Languages, Availability & Consents, Review.
   - **Haversine Distance & Radius Search**: Optional GPS or pincode/area search across `5 km`, `10 km`, and `15 km` radii.
   - **Digital Attendance & Private Chat**: QR + optional GPS check-in/check-out, employer approvals, and live SSE private messaging.

7. **Employer & Platform Administrator Portals**:
   - **Dashboard**: Real DB counts, countdown timer, job post wizard, applicant acceptance/rejection/completion, wages & Razorpay sandbox payouts, and live accepted roster.
   - **Platform Admin Console**: Dedicated administrator portal for platform metrics, complaints moderation & private evidence review, worker/employer suspension/restoration, document verification, review moderation, and immutable audit logs.

---

## 📁 Project Structure

```text
├── app.py                   # Flask server, RBAC, SSE brokers, security headers & REST endpoints
├── database.py              # PostgreSQL (pg8000) & SQLite adapter, v1-v11 migrations, backup/restore
├── document_service.py      # Magic-byte validation, private non-web storage & identity masking
├── geocoding_service.py     # Multi-provider geocoding & deterministic Haversine distance engine
├── payment_service.py       # Razorpay sandbox/production signature & webhook verification
├── qr_service.py            # Pure-Python ISO QR Code SVG generator for attendance check-in
├── sms_service.py           # Multi-provider OTP & consented SMS/WhatsApp dispatcher
├── gunicorn.conf.py         # Gunicorn gthread production configuration (SSE-safe)
├── render.yaml              # Render Blueprint (Web Service + Managed PostgreSQL)
├── Procfile                 # WSGI process declaration
├── requirements.txt         # Python dependencies (Flask, flask-cors, gunicorn, pg8000, argon2-cffi)
├── test_app.py              # Automated backend, workflow, database & security test suite
├── run.bat                  # Windows 1-click local startup script
├── .env.example             # Sample environment variables template
├── .gitignore               # Protects secrets (.env, tokens, keys, local .db, private_uploads, backups)
├── templates/
│   └── index.html           # Main responsive Gateway, Worker, Employer & Admin UI
└── static/
    ├── css/style.css        # Styling and responsive layout
    └── js/
        ├── api.js           # REST API client + EventSource SSE + polling fallback
        ├── app.js           # UI controllers for all portals
        ├── speech.js        # TTS/STT accessibility & WebAudio notifications
        └── translations.js  # Complete 8-language dictionary
```

---

## 🚀 Quick Start (Local Development)

### 1. Install Dependencies
```powershell
pip install -r requirements.txt
```

### 2. Configure Environment (Optional for local testing)
Copy `.env.example` to `.env` and fill in `BREVO_API_KEY` and/or `DATABASE_URL` (leave `DATABASE_URL` blank to use local SQLite):
```env
DATABASE_URL=postgresql://user:password@host/dbname?sslmode=require
BREVO_API_KEY=xkeysib-your-key-here
BREVO_SMS_SENDER=LabourLink
```

### 3. Run the Application
```powershell
python app.py
```
Or double-click `run.bat` on Windows, then visit `http://127.0.0.1:5000`.

### 4. Run Automated Tests
```powershell
python test_app.py
```

---

## ☁️ Cloud Deployment (Render + PostgreSQL Blueprint)

1. Push only tracked application files to GitHub (`.gitignore` excludes `.env`, `*token*.txt`, `*password*.txt`, `*api key*.txt`, `*.db`, `backups/`, `private_uploads/`).
2. Deploy using **`render.yaml`** (or create a Web Service + Managed PostgreSQL on Render):
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `gunicorn --config gunicorn.conf.py app:app`
   - **Health Check Path:** `/api/health`
3. Configure Production Environment Variables on Render:
   - `FLASK_ENV=production`
   - `SECRET_KEY` *(strong random secret so sessions survive restarts)*
   - `DATABASE_URL` *(production PostgreSQL connection string with `sslmode=require`)*
   - `ALLOWED_ORIGINS` / `CUSTOM_DOMAIN` *(e.g. `https://labourlink-1r6z.onrender.com`)*
   - `BREVO_API_KEY` and `BREVO_SMS_SENDER=LabourLink`
   - `ADMIN_SETUP_TOKEN` *(optional 16+ char secret used once if initializing the first Platform Admin via `POST /api/platform-admin/setup`; remove after setup)*
4. Create initial Platform Administrator via Render Shell (one-time setup):
   ```bash
   python database.py --setup-admin
   ```
5. Verify health & readiness after deployment:
   - `GET /api/health` -> `"status": "ok"`, `"engine": "PostgreSQL"`, `"persistent": true`, `"environment": "production"`
   - `GET /api/readyz` -> `"ready": true`, `"schema_version": 11`

---

## 🛠️ API Endpoints Summary

| Method | Endpoint | Description |
|---|---|---|
| `GET` | `/api/health` | Database connectivity & live metric diagnostics |
| `POST` | `/api/auth/send-otp` | Generates 6-digit OTP & dispatches via Brevo/SMS |
| `POST` | `/api/auth/verify-otp` | Verifies OTP & checks existing Worker/Admin account |
| `POST` | `/api/auth/admin/register` | Registers new Admin / Contractor account |
| `POST` | `/api/auth/admin/login` | Authenticates Admin by password or OTP |
| `PUT` | `/api/admin/profile` | Updates contractor profile in database |
| `POST` | `/api/admin/broadcast` | Sends live notification alert to confirmed workers |
| `GET` / `POST` | `/api/workers` | Lists filtered workers / registers new worker |
| `GET` / `PUT` | `/api/workers/<id>` | Reads or updates worker details |
| `POST` | `/api/workers/<id>/confirm` | Confirms worker directly & notifies worker |
| `GET` | `/api/workers/<id>/applications` | Lists jobs a worker has applied for |
| `GET` / `POST` | `/api/jobs` | Lists jobs / creates new job with duplicate guard |
| `GET` / `PUT` / `DELETE` | `/api/jobs/<id>` | Gets job + workers, updates status, or deletes job |
| `POST` | `/api/jobs/<id>/apply` | Submits worker application (idempotent) |
| `GET` | `/api/notifications` | Polling feed for real-time cross-portal alerts |
| `GET` | `/api/stats` | Real-time Worker, Job, Region & Assignment metrics |
