# DailyWork (LabourLink) – Unified Labor & Contractor Platform

A production-ready full-stack web application connecting daily wage workers with local contractors & employers, featuring real-time cloud **PostgreSQL** persistence, **Brevo OTP** delivery, real-time cross-device synchronization, **8 Indian languages**, Text-to-Speech (**TTS**), and Speech-to-Text (**STT**) voice dictation.

---

## 🌟 Key Features

1. **Gateway Role Selector ("Who are you?")**:
   - Landing role switcher between **Worker Portal** and **Employer / Admin Portal**.
   - Universal 8-language selector active immediately from the gateway.
   - Quick **"Switch Role"** and **"Log Out"** navigation buttons.

2. **Real-Time Mobile OTP Verification (Brevo + Simulator Fallback)**:
   - Supports **Brevo (`BREVO_API_KEY`)** Transactional SMS & Email OTP, plus Fast2SMS, 2Factor.in, and Twilio.
   - Normalizes phone formats (`+91`, spaces, leading `0`) to prevent duplicate accounts.
   - Built-in interactive OTP banner fallback with 1-click **"⚡ Auto-Fill Demo OTP"** for instant offline/demo verification.

3. **Cloud Database Persistence & Deduplication (`PostgreSQL` + `SQLite`)**:
   - Automatically connects to **PostgreSQL** (Neon / Supabase / Render PostgreSQL) via pure-Python `pg8000` when `DATABASE_URL` is configured, and falls back to local SQLite (`dailywork.db`) offline.
   - Starts clean by default with zero dummy records (`SEED_DEMO_DATA=true` enables sample demo data if needed).
   - Enforces deduplication for workers, admins, OTPs, active job postings, and job applications.

4. **Multilingual Support Across 8 Languages**:
   - English (`en`), Hindi (`hi`), Telugu (`te`), Tamil (`ta`), Kannada (`kn`), Urdu (`ur`), Bengali (`bn`), and Marathi (`mr`).
   - All labels, trade categories, placeholders, review grids, and dialogs adapt dynamically.

5. **Speech Accessibility Engine**:
   - **Text-To-Speech (`🔊`)**: Speaks form labels and prompts in regional Indian accents (`hi-IN`, `te-IN`, `ta-IN`, etc.).
   - **Speech-To-Text (`🎤`)**: Voice dictation inside text fields for workers who prefer speaking over typing.
   - **WebAudio Chime**: Alerts admins/workers cleanly when live updates arrive.

6. **Worker (User) Portal & Job Discovery**:
   - **5-Step Accessible Registration Wizard**: Personal Info, Skills & Wages, Experience & Languages, Availability & Tools, and Review & Consent.
   - **Available Jobs Feed**: Browse live jobs with wage/radius details, 1-click **"Apply"**, and persistent `✓ Applied` tracking.

7. **Admin / Contractor Portal**:
   - **Dashboard**: Real-time counts (Active Jobs, Registered Workers, Active Regions), shift countdown, and recent job posts.
   - **3-Step Post Job Wizard**: Trade category, worker count stepper, wage/schedule, site details, and interactive radius radar map (`5 km`, `10 km`, `15 km`).
   - **My Job Posts**: Toggle job status (`open` ↔ `live`), inspect applicants, or delete jobs.
   - **Registered Workers & Live Work List**: Voice/text search, trade & status filters, direct worker confirmation, real-time shift broadcast (`POST /api/admin/broadcast`), print/PDF dispatch, and persistent contractor profile settings.

---

## 📁 Project Structure

```text
├── app.py                   # Flask server & all Admin/Worker REST endpoints
├── database.py              # PostgreSQL (pg8000) & SQLite adapter + deduplication
├── sms_service.py           # Multi-provider OTP dispatcher (Brevo, Fast2SMS, 2Factor, Twilio)
├── requirements.txt         # Python dependencies (Flask, flask-cors, gunicorn, pg8000)
├── test_app.py              # Automated backend & anti-duplication test suite
├── run.bat                  # Windows 1-click local startup script
├── .env.example             # Sample environment variables template
├── .gitignore               # Protects secrets (.env, tokens, keys, local .db, .zip)
├── templates/
│   └── index.html           # Main responsive Gateway, Worker & Admin UI
└── static/
    ├── css/style.css        # Styling and responsive layout
    └── js/
        ├── api.js           # REST API client + 3-second real-time sync polling
        ├── app.js           # UI controllers for Gateway, Worker & Admin portals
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
BREVO_SMS_SENDER=DailyWork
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

## ☁️ Cloud Deployment (Render + Neon PostgreSQL)

1. Push the repository to GitHub (excluding `.env` and secret files).
2. Create a free PostgreSQL database on **[Neon (`neon.tech`)](https://neon.tech)** and copy the `postgresql://...` connection string.
3. On **[Render (`render.com`)](https://render.com)** create a **Web Service** connected to GitHub:
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `python app.py` (or `gunicorn app:app`)
4. Add Environment Variables on Render:
   - `DATABASE_URL` = *(your Neon `postgresql://...` URL)*
   - `BREVO_API_KEY` = *(your Brevo `xkeysib-...` API key)*
   - `BREVO_SMS_SENDER` = `DailyWork`
5. Verify database health at `/api/health`: expects `"status": "ok"`, `"engine": "PostgreSQL"`, and `"persistent": true`.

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
