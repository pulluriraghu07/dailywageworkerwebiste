// Labour Link Unified Application Controller

// Global State
window.currentAppLang = localStorage.getItem('dailywork_lang') || 'en';
let currentRole = 'gateway'; // 'gateway', 'worker', 'admin'
let currentWorkerStep = 1;
let currentAdminStep = 1;
let currentWorkerCount = 3;
let currentWorkerTab = 'register'; // 'register' or 'availableJobs'
let authTargetRole = 'worker';
let tempOtpData = null;
let otpCountdownTimer = null;

// XSS Protection Helper
function escapeHtml(val) {
  return String(val ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// Current Session (verified with server /api/auth/session on load)
let currentWorkerSession = JSON.parse(localStorage.getItem('dailywork_worker_user') || 'null');
let currentAdminSession = JSON.parse(localStorage.getItem('dailywork_admin_user') || 'null');
let currentPlatformAdminSession = JSON.parse(localStorage.getItem('labourlink_platform_admin') || 'null');

document.addEventListener('DOMContentLoaded', () => {
  initApp();
});

async function initApp() {
  // Setup language selector in navbar
  const langSelect = document.getElementById('langSelect');
  if (langSelect) {
    langSelect.value = window.currentAppLang;
    langSelect.addEventListener('change', (e) => setAppLanguage(e.target.value));
  }

  // Set min date for work date inputs to tomorrow
  const tomorrow = new Date();
  tomorrow.setDate(tomorrow.getDate() + 1);
  const minDateStr = tomorrow.toISOString().split('T')[0];
  const workDateInput = document.getElementById('workDate');
  if (workDateInput) {
    workDateInput.min = minDateStr;
    workDateInput.value = minDateStr;
  }

  // Apply saved language
  setAppLanguage(window.currentAppLang);

  // Setup Live Real-time Notification listeners
  setupLiveSyncListeners();

  // Verify real server-side session instead of trusting client localStorage blindly
  try {
    const sess = await window.api.getSession();
    if (!sess || !sess.authenticated) {
      currentWorkerSession = null;
      currentAdminSession = null;
      currentPlatformAdminSession = null;
      localStorage.removeItem('dailywork_worker_user');
      localStorage.removeItem('dailywork_admin_user');
      localStorage.removeItem('labourlink_platform_admin');
      showGateway();
      return;
    }

    if (sess.role === 'worker' && sess.user) {
      currentWorkerSession = { ...sess.user, mobile: sess.mobile };
      localStorage.setItem('dailywork_worker_user', JSON.stringify(currentWorkerSession));
      openWorkerPortal(false);
    } else if (sess.role === 'employer' && sess.user) {
      currentAdminSession = sess.user;
      localStorage.setItem('dailywork_admin_user', JSON.stringify(currentAdminSession));
      openAdminPortal(false);
    } else if (sess.role === 'platform_admin' && sess.user) {
      currentPlatformAdminSession = sess.user;
      localStorage.setItem('labourlink_platform_admin', JSON.stringify(currentPlatformAdminSession));
      openPlatformAdminPortal(false);
    } else {
      showGateway();
    }
  } catch (err) {
    showGateway();
  }
}

async function loadWorkerHeroStats() {
  try {
    const stats = await window.api.getStats();
    const wEl = document.getElementById('workerHeroWorkers');
    const jEl = document.getElementById('workerHeroJobs');
    const wageEl = document.getElementById('workerHeroWage');
    if (wEl) wEl.textContent = stats.total_workers ?? 0;
    if (jEl) jEl.textContent = stats.active_jobs ?? 0;
    if (wageEl) wageEl.textContent = `₹${stats.avg_daily_wage || 0}`;
  } catch {
    // Keep existing real values when offline
  }
}

// --- GATEWAY & ROLE SWITCHING ---
function showGateway() {
  currentRole = 'gateway';
  localStorage.setItem('dailywork_active_role', 'gateway');
  document.getElementById('gatewayView').style.display = 'flex';
  document.getElementById('workerPortalView').style.display = 'none';
  document.getElementById('adminPortalView').style.display = 'none';
  const paView = document.getElementById('platformAdminView');
  if (paView) paView.style.display = 'none';
  document.getElementById('navBadgePortal').textContent = 'GATEWAY';
  document.getElementById('navRoleSwitchBtn').style.display = 'none';
  document.getElementById('navLogoutBtn').style.display = 'none';
  document.getElementById('adminUserPill').style.display = 'none';
  document.getElementById('notifBellBtn').style.display = 'none';
  window.api.stopLiveSync();
}

function handleWorkerRoleChoice() {
  if (currentWorkerSession && currentWorkerSession.mobile) {
    openWorkerPortal();
  } else {
    authTargetRole = 'worker';
    openOtpModal('worker');
  }
}

function handleAdminRoleChoice() {
  if (currentAdminSession && currentAdminSession.mobile) {
    openAdminPortal();
  } else {
    authTargetRole = 'admin';
    openAdminAuthModal();
  }
}

function switchRole() {
  showGateway();
}

async function logout() {
  try {
    await window.api.logout();
  } catch {
    // Proceed clearing local state
  }
  if (typeof stopWorkerQrScan === 'function') stopWorkerQrScan();
  activeChatPartner = null;
  workerGpsCoords = null;
  adminJobCoords = null;
  currentWorkerSession = null;
  currentAdminSession = null;
  currentPlatformAdminSession = null;
  localStorage.removeItem('dailywork_worker_user');
  localStorage.removeItem('dailywork_admin_user');
  localStorage.removeItem('labourlink_platform_admin');
  showToast("Logged out securely");
  showGateway();
}

let workerGpsCoords = null;
let adminJobCoords = null;

// --- OPEN WORKER PORTAL ---
function openWorkerPortal(saveRole = true) {
  currentRole = 'worker';
  if (saveRole) localStorage.setItem('dailywork_active_role', 'worker');

  document.getElementById('gatewayView').style.display = 'none';
  document.getElementById('adminPortalView').style.display = 'none';
  const paView = document.getElementById('platformAdminView');
  if (paView) paView.style.display = 'none';
  document.getElementById('workerPortalView').style.display = 'block';

  document.getElementById('navBadgePortal').textContent = t('nav.worker');
  document.getElementById('navRoleSwitchBtn').style.display = 'inline-flex';
  document.getElementById('navLogoutBtn').style.display = 'inline-flex';
  document.getElementById('adminUserPill').style.display = 'none';
  document.getElementById('notifBellBtn').style.display = 'flex';

  // Pre-fill profile fields from verified session so workers can view & edit anytime
  hydrateWorkerFormFromSession();

  // Load real DB stats, available jobs & verification status
  loadWorkerHeroStats();
  loadAvailableJobsForWorker();
  loadWorkerVerifications();

  // Start real-time SSE + fallback notification sync for worker
  window.api.startLiveSync('worker');
  refreshUnreadNotificationBadge();
  refreshChatUnreadBadges();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function hydrateWorkerFormFromSession() {
  if (!currentWorkerSession) return;
  const setVal = (id, v) => { const el = document.getElementById(id); if (el && v !== undefined && v !== null) el.value = v; };
  const mobInput = document.getElementById('mobile');
  if (mobInput && currentWorkerSession.mobile) {
    mobInput.value = currentWorkerSession.mobile;
    mobInput.readOnly = true;
  }

  const w = currentWorkerSession.worker || (currentWorkerSession.id ? currentWorkerSession : null);
  if (!w || !w.id) return;

  setVal('fullName', w.name || '');
  setVal('age', w.age || '');
  setVal('gender', w.gender || '');
  setVal('address', w.address || '');
  setVal('pin', w.pincode || '');
  setVal('primaryCategory', w.primary_category || '');
  setVal('experience', w.experience || '');
  setVal('lastEmployer', w.last_employer || '');
  setVal('prevLocation', w.prev_location || '');
  setVal('workDesc', w.work_desc || '');
  setVal('projects', w.projects || '');
  setVal('education', w.education || '');
  setVal('certs', w.certs || '');
  setVal('startTime', w.start_time || '8:00 AM');
  setVal('endTime', w.end_time || '6:00 PM');
  setVal('emergContact', w.emergency_contact || '');

  if (w.latitude !== null && w.latitude !== undefined && w.longitude !== null && w.longitude !== undefined) {
    workerGpsCoords = { lat: Number(w.latitude), lng: Number(w.longitude) };
    const gpsEl = document.getElementById('workerGpsStatus');
    if (gpsEl) {
      gpsEl.textContent = w.gps_consent ? '✓ GPS location saved' : '✓ Area coordinates saved';
      gpsEl.style.color = 'var(--accent2)';
    }
  }

  if (w.preferred_radius_km) {
    document.querySelectorAll('#workerPrefRadiusChips .radio-chip').forEach(c => {
      c.classList.toggle('active', Number(c.dataset.km) === Number(w.preferred_radius_km));
    });
  }
  const smsCb = document.getElementById('workerSmsConsent');
  if (smsCb) smsCb.checked = Boolean(w.sms_notifications_consent);
  const waCb = document.getElementById('workerWhatsappConsent');
  if (waCb) waCb.checked = Boolean(w.whatsapp_notifications_consent);

  if (w.wage) {
    const numWage = parseInt(String(w.wage).replace(/[^\d]/g, ''), 10);
    if (numWage) {
      const slider = document.getElementById('wageSlider');
      if (slider) slider.value = numWage;
      updateWage(numWage);
    }
  }

  if (Array.isArray(w.skills) && w.skills.length) {
    document.querySelectorAll('#skillTags .skill-tag').forEach(el => {
      el.classList.toggle('selected', w.skills.includes(el.textContent.trim()));
    });
  }

  if (Array.isArray(w.available_days) && w.available_days.length) {
    document.querySelectorAll('#dayGrid .day-btn').forEach(el => {
      el.classList.toggle('selected', w.available_days.includes(el.textContent.trim()));
    });
  }

  if (w.availability_status) {
    document.querySelectorAll('#availabilityStatusChips .radio-chip').forEach(c => {
      c.classList.toggle('active', c.textContent.trim() === w.availability_status);
    });
  }

  const submitBtn = document.getElementById('submitRegBtn');
  if (submitBtn) submitBtn.textContent = '✓ Save Profile Changes';
}

async function requestWorkerGpsLocation(context = 'profile') {
  if (!navigator.geolocation) {
    showToast('⚠️ GPS is not supported in this browser. Address/Pincode matching works normally.');
    return;
  }
  const statusEl = document.getElementById('workerGpsStatus');
  if (statusEl) statusEl.textContent = 'Requesting GPS permission...';

  navigator.geolocation.getCurrentPosition(
    async (pos) => {
      const lat = Number(pos.coords.latitude.toFixed(6));
      const lng = Number(pos.coords.longitude.toFixed(6));
      workerGpsCoords = { lat, lng };
      if (statusEl) {
        statusEl.textContent = `✓ GPS location attached (~${Math.round(pos.coords.accuracy || 0)}m)`;
        statusEl.style.color = 'var(--accent2)';
      }
      const gpsBtn = document.getElementById('workerJobGpsBtn');
      if (gpsBtn) gpsBtn.style.borderColor = 'var(--accent2)';

      if (currentWorkerSession && currentWorkerSession.id) {
        try {
          const res = await window.api.updateWorker(currentWorkerSession.id, {
            latitude: lat,
            longitude: lng,
            gps_consent: true
          });
          if (res && res.worker) {
            currentWorkerSession = { ...res.worker, mobile: res.worker.mobile, worker: res.worker };
            localStorage.setItem('dailywork_worker_user', JSON.stringify(currentWorkerSession));
          }
        } catch {
          // Keep coords in session memory even if profile not yet submitted
        }
      }
      showToast('📍 GPS location saved for accurate distance matching');
      if (context === 'jobs' || currentWorkerTab === 'availableJobs') {
        loadAvailableJobsForWorker();
      }
    },
    (err) => {
      if (statusEl) {
        statusEl.textContent = 'Optional GPS declined — using Address/Pincode';
        statusEl.style.color = 'var(--muted)';
      }
      showToast('ℹ️ GPS optional: you can search using Pincode or District anytime.');
    },
    { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 }
  );
}

// --- OPEN ADMIN PORTAL ---
function openAdminPortal(saveRole = true) {
  currentRole = 'admin';
  if (saveRole) localStorage.setItem('dailywork_active_role', 'admin');

  document.getElementById('gatewayView').style.display = 'none';
  document.getElementById('workerPortalView').style.display = 'none';
  const paView = document.getElementById('platformAdminView');
  if (paView) paView.style.display = 'none';
  document.getElementById('adminPortalView').style.display = 'block';

  document.getElementById('navBadgePortal').textContent = t('nav.admin');
  document.getElementById('navRoleSwitchBtn').style.display = 'inline-flex';
  document.getElementById('navLogoutBtn').style.display = 'inline-flex';
  document.getElementById('adminUserPill').style.display = 'flex';
  document.getElementById('notifBellBtn').style.display = 'flex';

  const greetNameEl = document.getElementById('adminGreetingName');
  if (currentAdminSession && currentAdminSession.name) {
    document.getElementById('adminNameDisplay').textContent = currentAdminSession.name;
    const initials = currentAdminSession.name.split(' ').map(n => n[0]).join('').substring(0, 2).toUpperCase();
    document.getElementById('adminAvatarDisplay').textContent = initials || 'EM';
    if (greetNameEl) {
      const firstName = currentAdminSession.name.trim().split(' ')[0];
      greetNameEl.textContent = firstName ? `, ${firstName}` : '';
    }
  } else {
    if (greetNameEl) greetNameEl.textContent = '';
  }

  // Show default admin page
  showAdminPage('dashboard');

  // Start live sync for admin notifications
  window.api.startLiveSync('admin');
  refreshChatUnreadBadges();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

function openPlatformAdminPortal(saveRole = true) {
  currentRole = 'platform_admin';
  if (saveRole) localStorage.setItem('dailywork_active_role', 'platform_admin');

  document.getElementById('gatewayView').style.display = 'none';
  document.getElementById('workerPortalView').style.display = 'none';
  document.getElementById('adminPortalView').style.display = 'none';
  const paView = document.getElementById('platformAdminView');
  if (paView) paView.style.display = 'block';

  document.getElementById('navBadgePortal').textContent = 'PLATFORM ADMIN';
  document.getElementById('navRoleSwitchBtn').style.display = 'inline-flex';
  document.getElementById('navLogoutBtn').style.display = 'inline-flex';
  document.getElementById('adminUserPill').style.display = 'flex';
  document.getElementById('notifBellBtn').style.display = 'none';

  if (currentPlatformAdminSession) {
    document.getElementById('adminNameDisplay').textContent = currentPlatformAdminSession.name || 'Platform Admin';
    document.getElementById('adminAvatarDisplay').textContent = 'PA';
  }
  loadPlatformAdminOverview();
  window.scrollTo({ top: 0, behavior: 'smooth' });
}

// --- AUTH & OTP FLOW ---
function openOtpModal(role = 'worker') {
  authTargetRole = role;
  document.getElementById('otpModalTitle').textContent = role === 'worker' ? t('auth.worker.title') : t('auth.admin.title');
  document.getElementById('otpModalSub').textContent = role === 'worker' ? t('auth.worker.sub') : t('auth.admin.sub');
  document.getElementById('otpPhoneStep').style.display = 'block';
  document.getElementById('otpVerifyStep').style.display = 'none';
  document.getElementById('authMobileInput').value = '';
  clearOtpInputs();

  document.getElementById('authOtpModal').classList.add('show');
  setTimeout(() => document.getElementById('authMobileInput').focus(), 150);
}

function closeAuthModal() {
  document.getElementById('authOtpModal').classList.remove('show');
  document.getElementById('adminAuthModal').classList.remove('show');
  const paModal = document.getElementById('platformAdminAuthModal');
  if (paModal) paModal.classList.remove('show');
  if (otpCountdownTimer) clearInterval(otpCountdownTimer);
}

async function requestOtp() {
  const phone = document.getElementById('authMobileInput').value.trim();
  if (!phone || phone.length < 10) {
    showToast("⚠️ Please enter a valid 10-digit mobile number");
    return;
  }

  const btn = document.getElementById('sendOtpBtn');
  btn.disabled = true;
  btn.textContent = "Sending...";

  const purpose = authTargetRole === 'admin' ? 'employer_signup' : 'auth';
  try {
    const res = await window.api.sendOtp(phone, purpose);
    tempOtpData = res;

    // Switch to OTP entry step (never auto-fill or expose OTP in browser)
    document.getElementById('otpPhoneStep').style.display = 'none';
    document.getElementById('otpVerifyStep').style.display = 'block';
    document.getElementById('otpSentToText').textContent = `+91 ${res.mobile}`;

    const firstDigit = document.getElementById('otp1');
    if (firstDigit) firstDigit.focus();

    startOtpCountdown(60);

    if (res.real_sms_sent) {
      showToast(`📲 Real SMS sent to +91 ${res.mobile} via ${res.provider}!`);
    } else if (res.sms_status) {
      showToast(`⚠️ ${res.sms_status}`);
    } else {
      showToast(`✓ Verification code sent to +91 ${res.mobile}`);
    }
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Failed to send OTP'}`);
  } finally {
    btn.disabled = false;
    btn.textContent = t('auth.btn.sendOtp');
  }
}

function handleOtpDigitInput(el, nextId, prevId) {
  if (el.value.length === 1 && nextId) {
    const nextEl = document.getElementById(nextId);
    if (nextEl) nextEl.focus();
  }
}

function handleOtpKeyDown(e, el, prevId) {
  if (e.key === 'Backspace' && !el.value && prevId) {
    const prevEl = document.getElementById(prevId);
    if (prevEl) prevEl.focus();
  }
}

function clearOtpInputs() {
  for (let i = 1; i <= 6; i++) {
    const el = document.getElementById('otp' + i);
    if (el) el.value = '';
  }
}

function getEnteredOtp() {
  let code = '';
  for (let i = 1; i <= 6; i++) {
    const el = document.getElementById('otp' + i);
    code += el ? el.value.trim() : '';
  }
  return code;
}

function startOtpCountdown(seconds) {
  if (otpCountdownTimer) clearInterval(otpCountdownTimer);
  let remaining = seconds;
  const resendBtn = document.getElementById('resendOtpBtn');
  const timerSpan = document.getElementById('otpTimerSpan');

  resendBtn.disabled = true;
  resendBtn.style.opacity = '0.5';

  otpCountdownTimer = setInterval(() => {
    remaining--;
    if (timerSpan) timerSpan.textContent = `(${remaining}s)`;
    if (remaining <= 0) {
      clearInterval(otpCountdownTimer);
      resendBtn.disabled = false;
      resendBtn.style.opacity = '1';
      if (timerSpan) timerSpan.textContent = '';
    }
  }, 1000);
}

async function verifyEnteredOtp() {
  const phone = tempOtpData ? tempOtpData.mobile : document.getElementById('authMobileInput').value.trim();
  const otp = getEnteredOtp();

  if (!otp || otp.length < 6) {
    showToast("⚠️ Please enter the complete 6-digit OTP");
    return;
  }

  const btn = document.getElementById('verifyOtpBtn');
  btn.disabled = true;
  btn.textContent = "Verifying...";

  const apiRole = authTargetRole === 'admin' ? 'employer' : 'worker';
  const purpose = authTargetRole === 'admin' ? 'employer_signup' : 'auth';

  try {
    const res = await window.api.verifyOtp(phone, otp, apiRole, purpose);

    closeAuthModal();

    if (authTargetRole === 'worker') {
      currentWorkerSession = {
        mobile: res.mobile || phone,
        name: res.worker ? res.worker.name : '',
        id: res.worker ? res.worker.id : null,
        worker: res.worker
      };
      localStorage.setItem('dailywork_worker_user', JSON.stringify(currentWorkerSession));
      showToast("✓ Mobile number verified!");
      openWorkerPortal();

      if (res.is_registered_worker && res.worker) {
        showToast(`👋 Welcome back, ${res.worker.name}!`);
      }
    } else if (authTargetRole === 'admin') {
      if (res.is_registered_admin && res.admin) {
        currentAdminSession = res.admin;
        localStorage.setItem('dailywork_admin_user', JSON.stringify(currentAdminSession));
        showToast(`👋 Welcome, ${res.admin.name}!`);
        openAdminPortal();
      } else {
        openAdminSignupDetailsModal(res.mobile || phone);
      }
    }
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Invalid OTP. Try again.'}`);
  } finally {
    btn.disabled = false;
    btn.textContent = t('auth.btn.verify');
  }
}

// --- ADMIN PASSWORD LOGIN, RESET & SIGNUP ---
function openAdminAuthModal() {
  document.getElementById('adminAuthModal').classList.add('show');
  switchAdminAuthTab('login');
}

function switchAdminAuthTab(tab) {
  const loginForm = document.getElementById('adminLoginForm');
  const resetForm = document.getElementById('adminResetForm');
  const signupTabPrompt = document.getElementById('adminSignupTabPrompt');
  if (tab === 'login') {
    if (loginForm) loginForm.style.display = 'block';
    if (resetForm) resetForm.style.display = 'none';
    if (signupTabPrompt) signupTabPrompt.style.display = 'block';
  } else if (tab === 'reset') {
    if (loginForm) loginForm.style.display = 'none';
    if (resetForm) resetForm.style.display = 'block';
    if (signupTabPrompt) signupTabPrompt.style.display = 'none';
  } else {
    document.getElementById('adminAuthModal').classList.remove('show');
    openOtpModal('admin');
  }
}

async function handleAdminPasswordLogin() {
  const mobile = document.getElementById('adminLoginMobile').value.trim();
  const password = document.getElementById('adminLoginPassword').value.trim();

  if (!mobile || !password) {
    showToast("⚠️ Mobile number and password are required");
    return;
  }

  try {
    const res = await window.api.adminLogin(mobile, password);
    currentAdminSession = res.admin;
    localStorage.setItem('dailywork_admin_user', JSON.stringify(currentAdminSession));
    document.getElementById('adminAuthModal').classList.remove('show');
    showToast(`✓ Welcome, ${res.admin.name}!`);
    openAdminPortal();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Login failed'}`);
  }
}

async function requestEmployerPasswordReset() {
  const mobile = document.getElementById('resetPwdMobile')?.value.trim();
  if (!mobile || mobile.length < 10) {
    showToast("⚠️ Enter a valid 10-digit registered mobile number");
    return;
  }
  const btn = document.getElementById('sendResetOtpBtn');
  if (btn) btn.disabled = true;
  try {
    const res = await window.api.requestPasswordReset(mobile, 'employer');
    showToast(`📲 ${res.message}`);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not request reset OTP'}`);
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function submitEmployerPasswordReset() {
  const mobile = document.getElementById('resetPwdMobile')?.value.trim();
  const otp = document.getElementById('resetPwdOtp')?.value.trim();
  const newPwd = document.getElementById('resetPwdNew')?.value.trim();

  if (!mobile || !otp || !newPwd) {
    showToast("⚠️ Mobile, OTP, and new password are required");
    return;
  }
  if (newPwd.length < 8 || !/[a-zA-Z]/.test(newPwd) || !/\d/.test(newPwd)) {
    showToast("⚠️ Password must be at least 8 characters with letters and numbers");
    return;
  }

  try {
    const res = await window.api.resetPassword(mobile, otp, newPwd, 'employer');
    showToast(`✓ ${res.message}`);
    document.getElementById('adminLoginMobile').value = mobile;
    switchAdminAuthTab('login');
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Password reset failed'}`);
  }
}

function openPlatformAdminAuthModal() {
  if (currentPlatformAdminSession) {
    openPlatformAdminPortal();
    return;
  }
  const modal = document.getElementById('platformAdminAuthModal');
  if (modal) modal.classList.add('show');
}

async function handlePlatformAdminLogin() {
  const mobile = document.getElementById('paLoginMobile')?.value.trim();
  const password = document.getElementById('paLoginPassword')?.value.trim();
  if (!mobile || !password) {
    showToast("⚠️ Mobile number and password are required");
    return;
  }
  try {
    const res = await window.api.platformAdminLogin(mobile, password);
    currentPlatformAdminSession = res.platform_admin;
    localStorage.setItem('labourlink_platform_admin', JSON.stringify(currentPlatformAdminSession));
    closeAuthModal();
    showToast(`🛡️ Signed in as ${currentPlatformAdminSession.name}`);
    openPlatformAdminPortal();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Platform admin login failed'}`);
  }
}

let cachedPlatformOverview = null;

function _cmpStatusBadgeClass(status) {
  const s = String(status || '').toLowerCase();
  if (s === 'resolved') return 'att-badge-ok';
  if (s === 'rejected') return 'att-badge-bad';
  return 'att-badge-warn';
}

function renderPlatformComplaintsFiltered() {
  const container = document.getElementById('paComplaintsContainer');
  if (!container || !cachedPlatformOverview) return;
  const filterVal = document.getElementById('paComplaintStatusFilter')?.value || '';
  const complaints = (cachedPlatformOverview.complaints || []).filter(c => {
    const st = c.display_status || (c.status === 'Open' ? 'Submitted' : c.status);
    return !filterVal || st === filterVal;
  });

  if (!complaints.length) {
    container.innerHTML = `<div style="text-align:center;padding:30px;color:var(--muted)">No complaints matching the current filter.</div>`;
    return;
  }

  container.innerHTML = complaints.map(c => {
    const cid = Number(c.id);
    const code = escapeHtml(c.complaint_code || `CMP-${100000 + cid}`);
    const st = c.display_status || (c.status === 'Open' ? 'Submitted' : c.status);
    const badgeCls = _cmpStatusBadgeClass(st);
    const relBits = [];
    if (c.job_id) relBits.push(`Job: ${escapeHtml(c.job_title || c.job_id)} (${escapeHtml(c.job_id)})`);
    if (c.payment_ref) relBits.push(`Payment: ${escapeHtml(c.payment_ref)}`);
    else if (c.wage_id) relBits.push(`Wage #${Number(c.wage_id)}`);
    if (c.against_id) relBits.push(`Against: ${escapeHtml(c.against_type || 'account')} ${escapeHtml(c.against_id)}`);

    const evLinks = (c.evidence || []).map(ev => `
      <a class="btn-secondary" href="${escapeHtml(window.api.getComplaintEvidenceUrl(Number(ev.id)))}" target="_blank" rel="noopener noreferrer" style="padding:4px 9px;font-size:0.74rem;text-decoration:none">
        📎 ${escapeHtml(ev.original_filename)} (${Math.max(1, Math.round((ev.file_size_bytes || 0) / 1024))} KB)
      </a>
    `).join(' ');

    return `
      <div class="job-card" style="margin-bottom:12px;align-items:flex-start">
        <div style="flex:1;min-width:260px">
          <div style="font-weight:700">
            <span style="color:var(--accent)">${code}</span> · ${escapeHtml(c.category)}
            <span class="${badgeCls}" style="margin-left:6px">${escapeHtml(st)}</span>
          </div>
          <div style="font-size:0.84rem;color:var(--text);margin-top:5px">${escapeHtml(c.description)}</div>
          <div style="font-size:0.75rem;color:var(--muted);margin-top:4px">
            Filed by <strong>${escapeHtml(c.complainant_name || c.complainant_id)}</strong> (${escapeHtml(c.complainant_type)})
            ${c.created_at ? ` · ${escapeHtml(c.created_at)}` : ''}
          </div>
          ${relBits.length ? `<div style="font-size:0.74rem;color:var(--muted);margin-top:3px">${relBits.join(' · ')}</div>` : ''}
          ${evLinks ? `<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap">${evLinks}</div>` : ''}
          ${c.resolution_notes ? `<div style="font-size:0.76rem;color:var(--accent2);margin-top:6px">Resolution Notes: ${escapeHtml(c.resolution_notes)}</div>` : ''}
          <div style="margin-top:8px">
            <input type="text" id="paCmpNotes_${cid}" value="${escapeHtml(c.resolution_notes || '')}" placeholder="Resolution notes (required when resolving or rejecting)" style="max-width:420px;padding:6px 10px;font-size:0.78rem">
          </div>
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
          ${st !== 'Under Review' && st !== 'Resolved' && st !== 'Rejected'
            ? `<button class="btn-secondary" style="padding:6px 10px;font-size:0.76rem" onclick="updatePlatformComplaint(${cid}, 'Under Review')">Under Review</button>`
            : ''}
          ${st !== 'Resolved'
            ? `<button class="confirm-btn" onclick="updatePlatformComplaint(${cid}, 'Resolved')">✓ Resolve</button>`
            : ''}
          ${st !== 'Rejected'
            ? `<button class="btn-secondary" style="padding:6px 10px;font-size:0.76rem;color:var(--danger)" onclick="updatePlatformComplaint(${cid}, 'Rejected')">Reject</button>`
            : ''}
        </div>
      </div>
    `;
  }).join('');
}

function renderPlatformAccountsFiltered() {
  const container = document.getElementById('paAccountsContainer');
  if (!container || !cachedPlatformOverview) return;
  const q = (document.getElementById('paAccountSearchInput')?.value || '').trim().toLowerCase();
  const roleFilter = document.getElementById('paAccountRoleFilter')?.value || '';

  const rows = [];
  if (roleFilter === '' || roleFilter === 'worker' || roleFilter === 'suspended') {
    (cachedPlatformOverview.workers || []).forEach(w => {
      const active = Number(w.is_active ?? 1) === 1;
      if (roleFilter === 'suspended' && active) return;
      rows.push({
        type: 'worker',
        id: w.id,
        name: w.name,
        subtitle: w.primary_category || 'Worker',
        mobile: w.mobile || '',
        verified: Boolean(w.is_verified),
        rating: Number(w.rating_avg || 0),
        total_ratings: Number(w.total_ratings || 0),
        is_active: active,
        suspended_reason: w.suspended_reason || ''
      });
    });
  }
  if (roleFilter === '' || roleFilter === 'employer' || roleFilter === 'suspended') {
    (cachedPlatformOverview.employers || []).forEach(e => {
      const active = Number(e.is_active ?? 1) === 1;
      if (roleFilter === 'suspended' && active) return;
      rows.push({
        type: 'employer',
        id: e.id,
        name: e.company ? `${e.company} (${e.name})` : e.name,
        subtitle: e.region || 'Employer',
        mobile: e.mobile || '',
        verified: Boolean(e.is_verified),
        rating: Number(e.rating_avg || 0),
        total_ratings: Number(e.total_ratings || 0),
        is_active: active,
        suspended_reason: e.suspended_reason || ''
      });
    });
  }

  const filtered = q
    ? rows.filter(r =>
        (r.name || '').toLowerCase().includes(q) ||
        (r.id || '').toLowerCase().includes(q) ||
        (r.mobile || '').toLowerCase().includes(q) ||
        (r.subtitle || '').toLowerCase().includes(q)
      )
    : rows;

  if (!filtered.length) {
    container.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">No matching worker or employer accounts found.</div>`;
    return;
  }

  container.innerHTML = filtered.slice(0, 60).map(acc => {
    const safeType = escapeHtml(acc.type);
    const safeId = escapeHtml(acc.id);
    const stBadge = acc.is_active
      ? `<span class="att-badge-ok">Active</span>`
      : `<span class="att-badge-bad">Suspended</span>`;
    const verBadge = acc.verified ? `<span class="att-badge-ok" style="margin-left:6px">✓ Verified</span>` : '';
    const ratStr = acc.total_ratings > 0 ? ` · ★ ${acc.rating.toFixed(1)} (${acc.total_ratings})` : '';
    return `
      <div class="job-card" style="margin-bottom:10px">
        <div style="flex:1">
          <div style="font-weight:700">
            ${escapeHtml(acc.name)} <span style="font-size:0.76rem;color:var(--muted)">(${safeType} · ${safeId})</span>
            ${stBadge}${verBadge}
          </div>
          <div style="font-size:0.78rem;color:var(--muted);margin-top:3px">
            ${escapeHtml(acc.subtitle)}${acc.mobile ? ` · 📱 ${escapeHtml(acc.mobile)}` : ''}${ratStr}
          </div>
          ${acc.suspended_reason ? `<div style="font-size:0.75rem;color:var(--danger);margin-top:4px">Suspension Reason: ${escapeHtml(acc.suspended_reason)}</div>` : ''}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap">
          ${acc.is_active
            ? `<button class="btn-secondary" style="padding:6px 10px;font-size:0.76rem;color:var(--danger)" onclick="moderatePlatformAccount('${safeType}','${safeId}','suspend')">🚫 Suspend</button>`
            : `<button class="confirm-btn" onclick="moderatePlatformAccount('${safeType}','${safeId}','restore')">✓ Restore</button>`}
        </div>
      </div>
    `;
  }).join('');
}

async function loadPlatformAdminOverview() {
  try {
    const data = await window.api.getPlatformAdminOverview();
    cachedPlatformOverview = data;
    const s = data.stats || {};
    const setTxt = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
    setTxt('paTotalWorkers', s.total_workers ?? 0);
    setTxt('paTotalEmployers', s.total_employers ?? 0);
    setTxt('paActiveJobs', s.active_jobs ?? 0);
    setTxt('paOpenComplaints', s.open_complaints_count ?? 0);

    renderPlatformComplaintsFiltered();
    renderPlatformAccountsFiltered();

    const suspContainer = document.getElementById('paSuspiciousContainer');
    if (suspContainer) {
      const susp = data.suspicious_activity || {};
      const reportedJobs = susp.reported_jobs || [];
      const flaggedTargets = susp.flagged_targets || [];
      const jobsList = data.jobs || [];

      const parts = [];
      if (flaggedTargets.length) {
        parts.push(`
          <div style="font-size:0.84rem;font-weight:700;margin-bottom:6px;color:var(--danger)">Accounts with Reported Complaints</div>
          ${flaggedTargets.map(ft => `
            <div class="job-card" style="margin-bottom:8px">
              <div>
                <strong>${escapeHtml(ft.account_type || 'account')} (${escapeHtml(ft.account_id)})</strong>
                <div style="font-size:0.76rem;color:var(--muted)">Total complaints: ${Number(ft.complaint_count || 0)} · Open/Active: ${Number(ft.open_count || 0)}</div>
              </div>
              <span class="att-badge-warn">Flagged</span>
            </div>
          `).join('')}
        `);
      }

      const jobsToShow = reportedJobs.length ? reportedJobs : jobsList.slice(0, 12);
      if (!jobsToShow.length) {
        parts.push(`<div style="text-align:center;padding:24px;color:var(--muted)">No reported jobs or suspicious activity detected.</div>`);
      } else {
        parts.push(`<div style="font-size:0.84rem;font-weight:700;margin:10px 0 6px">${reportedJobs.length ? 'Reported / Moderated Jobs' : 'Active & Recent Jobs (Moderation Controls)'}</div>`);
        parts.push(jobsToShow.map(j => {
          const jid = escapeHtml(j.id);
          const isSusp = j.status === 'suspended';
          const badge = isSusp ? `<span class="att-badge-bad" style="margin-left:6px">Suspended</span>` : `<span class="status-pill status-open" style="margin-left:6px">${escapeHtml(j.status || 'open')}</span>`;
          const cmpMeta = Number(j.complaint_count || 0) > 0 ? ` · ⚖️ ${Number(j.complaint_count)} complaint(s)` : '';
          return `
            <div class="job-card" style="margin-bottom:8px">
              <div style="flex:1">
                <div style="font-weight:700">${escapeHtml(j.job_title || j.work_type || jid)} (${jid})${badge}</div>
                <div style="font-size:0.76rem;color:var(--muted);margin-top:3px">Employer: ${escapeHtml(j.employer_name || j.employer?.company || j.employer_id || 'N/A')}${cmpMeta}</div>
                ${j.moderation_reason ? `<div style="font-size:0.75rem;color:var(--danger);margin-top:3px">Moderation Note: ${escapeHtml(j.moderation_reason)}</div>` : ''}
              </div>
              <div style="display:flex;gap:6px">
                ${!isSusp
                  ? `<button class="btn-secondary" style="padding:6px 10px;font-size:0.76rem;color:var(--danger)" onclick="moderatePlatformJob('${jid}','suspend')">🚫 Suspend Job</button>`
                  : `<button class="confirm-btn" onclick="moderatePlatformJob('${jid}','restore')">✓ Restore Job</button>`}
              </div>
            </div>
          `;
        }).join(''));
      }
      suspContainer.innerHTML = parts.join('');
    }

    const verifContainer = document.getElementById('paVerificationsContainer');
    if (verifContainer) {
      const docs = data.verifications || [];
      if (!docs.length) {
        verifContainer.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">No document verification submissions yet.</div>`;
      } else {
        verifContainer.innerHTML = docs.map(d => {
          const stClass = d.status === 'Verified' ? 'att-badge-ok' : (d.status === 'Rejected' ? 'att-badge-bad' : 'att-badge-warn');
          const idTail = d.doc_number_masked ? ` · ID: ${escapeHtml(d.doc_number_masked)}` : '';
          const fileUrl = window.api.getVerificationFileUrl(Number(d.id));
          return `
            <div class="job-card" style="margin-bottom:10px">
              <div style="flex:1">
                <div style="font-weight:700">
                  ${escapeHtml(d.owner_name || d.owner_id)} (${escapeHtml(d.owner_type)}) · ${escapeHtml(d.doc_type.replace(/_/g, ' '))}
                  <span class="${stClass}" style="margin-left:6px">${escapeHtml(d.status)}</span>
                </div>
                <div style="font-size:0.8rem;color:var(--muted);margin-top:4px">
                  File: ${escapeHtml(d.original_filename)} (${Math.max(1, Math.round((d.file_size_bytes || 0) / 1024))} KB)${idTail}
                </div>
                ${d.rejection_reason ? `<div style="font-size:0.76rem;color:var(--danger);margin-top:4px">Rejection Reason: ${escapeHtml(d.rejection_reason)}</div>` : ''}
                ${d.status === 'Pending' ? `
                  <div style="margin-top:8px">
                    <input type="text" id="paVerifReason_${Number(d.id)}" placeholder="Reason (required if rejecting)" style="max-width:340px;padding:6px 10px;font-size:0.78rem">
                  </div>
                ` : ''}
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
                <a class="btn-secondary" href="${escapeHtml(fileUrl)}" target="_blank" rel="noopener noreferrer" style="padding:6px 10px;font-size:0.76rem;text-decoration:none">👁 View File</a>
                ${d.status !== 'Verified' ? `<button class="confirm-btn" onclick="decidePlatformVerification(${Number(d.id)}, 'Verified')">✓ Verify</button>` : ''}
                ${d.status !== 'Rejected' ? `<button class="btn-secondary" style="padding:6px 10px;font-size:0.76rem;color:var(--danger)" onclick="decidePlatformVerification(${Number(d.id)}, 'Rejected')">Reject</button>` : ''}
              </div>
            </div>
          `;
        }).join('');
      }
    }

    const revContainer = document.getElementById('paReviewsContainer');
    if (revContainer) {
      const revs = data.reviews || [];
      if (!revs.length) {
        revContainer.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">No reviews submitted yet.</div>`;
      } else {
        revContainer.innerHTML = revs.map(r => {
          const stars = '★'.repeat(Number(r.rating || 0)) + '☆'.repeat(Math.max(0, 5 - Number(r.rating || 0)));
          const stClass = r.is_hidden ? 'att-badge-bad' : 'att-badge-ok';
          return `
            <div class="job-card" style="margin-bottom:10px">
              <div style="flex:1">
                <div style="font-weight:700">
                  <span style="color:var(--accent)">${stars}</span> (${Number(r.rating)}/5) ·
                  ${escapeHtml(r.reviewer_name || r.reviewer_id)} → ${escapeHtml(r.target_name || r.target_id)}
                  <span class="${stClass}" style="margin-left:6px">${escapeHtml(r.moderation_status || (r.is_hidden ? 'Hidden' : 'Visible'))}</span>
                </div>
                <div style="font-size:0.8rem;color:var(--muted);margin-top:4px">
                  Job: ${escapeHtml(r.job_title || r.job_id || 'Completed Shift')}
                  ${r.comment ? ` · “${escapeHtml(r.comment)}”` : ' · (Star rating only)'}
                </div>
                ${r.moderation_reason ? `<div style="font-size:0.75rem;color:var(--danger);margin-top:3px">Moderation Note: ${escapeHtml(r.moderation_reason)}</div>` : ''}
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                ${!r.is_hidden
                  ? `<button class="btn-secondary" style="padding:6px 10px;font-size:0.76rem;color:var(--danger)" onclick="moderatePlatformReview(${Number(r.id)}, 'hide')">Hide</button>`
                  : `<button class="confirm-btn" onclick="moderatePlatformReview(${Number(r.id)}, 'restore')">Restore</button>`}
              </div>
            </div>
          `;
        }).join('');
      }
    }

    const auditContainer = document.getElementById('paAuditLogsContainer');
    if (auditContainer) {
      const logs = data.audit_logs || [];
      if (!logs.length) {
        auditContainer.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">No administrator moderation actions recorded yet.</div>`;
      } else {
        auditContainer.innerHTML = `
          <div class="workers-table-wrap">
            <table class="workers-table">
              <thead>
                <tr>
                  <th>Time (UTC)</th>
                  <th>Admin</th>
                  <th>Action</th>
                  <th>Target</th>
                  <th>Reason / Details</th>
                </tr>
              </thead>
              <tbody>
                ${logs.map(l => `
                  <tr>
                    <td style="white-space:nowrap;font-size:0.76rem">${escapeHtml(l.created_at || '')}</td>
                    <td>${escapeHtml(l.actor_name || l.actor_id)}</td>
                    <td><span class="job-pill">${escapeHtml(l.action)}</span></td>
                    <td style="font-size:0.78rem">${escapeHtml(l.target_type)}: ${escapeHtml(l.target_id)}</td>
                    <td style="font-size:0.78rem;color:var(--muted)">${escapeHtml(l.reason || '—')}</td>
                  </tr>
                `).join('')}
              </tbody>
            </table>
          </div>
        `;
      }
    }

    renderPlatformIntegrations(data.integrations || []);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Unable to load platform overview'}`);
  }
}

function renderPlatformIntegrations(items) {
  const container = document.getElementById('paIntegrationsContainer');
  if (!container) return;
  if (!Array.isArray(items) || !items.length) {
    container.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">Integration status unavailable.</div>`;
    return;
  }
  container.innerHTML = items.map(it => {
    const st = it.status || 'Not Configured';
    const cls = st === 'Connected' ? 'att-badge-ok' : (st === 'Error' ? 'att-badge-bad' : 'att-badge-warn');
    const envNames = Array.isArray(it.required_env_vars) ? it.required_env_vars.join(', ') : '';
    const testedMeta = it.last_tested_at ? ` · Last tested: ${escapeHtml(it.last_tested_at)}` : '';
    return `
      <div class="job-card" style="margin-bottom:10px">
        <div style="flex:1">
          <div style="font-weight:700">
            ${escapeHtml(it.name)}
            <span class="${cls}" style="margin-left:6px">${escapeHtml(st)}</span>
          </div>
          <div style="font-size:0.8rem;color:var(--muted);margin-top:4px">
            Provider: <strong>${escapeHtml(it.active_provider || 'None')}</strong>${testedMeta}
          </div>
          <div style="font-size:0.78rem;margin-top:4px">${escapeHtml(it.message || '')}</div>
          ${envNames ? `<div style="font-size:0.72rem;color:var(--muted);margin-top:4px">Render Env Vars: <code>${escapeHtml(envNames)}</code></div>` : ''}
        </div>
        <div style="display:flex;align-items:center">
          <button class="btn-secondary" style="padding:6px 12px;font-size:0.76rem" onclick="runPlatformIntegrationTest('${escapeHtml(it.id)}')">🧪 Test</button>
        </div>
      </div>
    `;
  }).join('');
}

async function runPlatformIntegrationTest(integrationId = 'all') {
  const btn = document.getElementById('paRunIntegrationTestsBtn');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Testing...';
  }
  try {
    const res = await window.api.testPlatformAdminIntegrations(integrationId);
    renderPlatformIntegrations(res.integrations || []);
    showToast('✓ Live configuration check completed');
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Integration test failed'}`);
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = '🧪 Run Live Configuration Tests';
    }
  }
}

async function updatePlatformComplaint(complaintId, status) {
  const inp = document.getElementById(`paCmpNotes_${complaintId}`);
  let notes = inp ? inp.value.trim() : '';
  if ((status === 'Resolved' || status === 'Rejected') && !notes) {
    notes = window.prompt(`Enter resolution notes to mark complaint as ${status}:`, '') || '';
    if (!notes.trim()) {
      showToast('⚠️ Resolution notes are required when resolving or rejecting a complaint.');
      return;
    }
  }
  try {
    await window.api.resolveComplaint(complaintId, notes, status);
    showToast(`✓ Complaint updated to ${status}`);
    loadPlatformAdminOverview();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update complaint'}`);
  }
}

async function resolvePlatformComplaint(complaintId) {
  return updatePlatformComplaint(complaintId, 'Resolved');
}

async function moderatePlatformAccount(targetType, targetId, action) {
  let reason = '';
  if (action === 'suspend') {
    reason = window.prompt(`Enter suspension reason for ${targetType} ${targetId}:`, '') || '';
    if (!reason.trim()) {
      showToast('⚠️ A suspension reason is required.');
      return;
    }
  } else {
    reason = 'Restored by Platform Administrator';
  }
  try {
    await window.api.moderateAccount(targetType, targetId, action, reason);
    showToast(`✓ Account ${action === 'suspend' ? 'suspended' : 'restored'}`);
    loadPlatformAdminOverview();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update account status'}`);
  }
}

async function moderatePlatformJob(jobId, action) {
  let reason = '';
  if (action === 'suspend') {
    reason = window.prompt(`Reason for suspending reported job ${jobId}:`, '') || '';
    if (!reason.trim()) {
      showToast('⚠️ A moderation reason is required to suspend a job.');
      return;
    }
  } else {
    reason = 'Job restored after review';
  }
  try {
    await window.api.moderateJob(jobId, action, reason);
    showToast(`✓ Job ${action === 'suspend' ? 'suspended' : 'restored'}`);
    loadPlatformAdminOverview();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not moderate job'}`);
  }
}

async function decidePlatformVerification(docId, decision) {
  const reasonInp = document.getElementById(`paVerifReason_${docId}`);
  let reason = reasonInp ? reasonInp.value.trim() : '';
  if (decision === 'Rejected' && !reason) {
    reason = window.prompt('Enter rejection reason (visible to user):') || '';
    if (!reason.trim()) {
      showToast('⚠️ A rejection reason is required when rejecting a document.');
      return;
    }
  }
  try {
    await window.api.decideVerification(docId, decision, reason);
    showToast(`✓ Verification document marked ${decision}`);
    loadPlatformAdminOverview();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update verification status'}`);
  }
}

async function moderatePlatformReview(reviewId, action) {
  let reason = '';
  if (action === 'hide') {
    reason = window.prompt('Reason for hiding this inappropriate review:', 'Inappropriate or abusive language') || '';
    if (!reason.trim()) return;
  }
  try {
    await window.api.moderateReview(reviewId, action, reason);
    showToast(`✓ Review ${action === 'hide' ? 'hidden from public view' : 'restored'}`);
    loadPlatformAdminOverview();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not moderate review'}`);
  }
}

function openAdminSignupDetailsModal(verifiedMobile) {
  document.getElementById('adminSignupDetailsModal').classList.add('show');
  document.getElementById('adminSignupMobile').value = verifiedMobile;
}

async function handleAdminDetailsSubmit() {
  const name = document.getElementById('adminSignupName').value.trim();
  const mobile = document.getElementById('adminSignupMobile').value.trim();
  const password = document.getElementById('adminSignupPassword').value.trim();
  const company = document.getElementById('adminSignupCompany').value.trim();
  const region = document.getElementById('adminSignupRegion').value;

  if (!name || !password) {
    showToast("⚠️ Please provide full name and password");
    return;
  }
  if (password.length < 8 || !/[a-zA-Z]/.test(password) || !/\d/.test(password)) {
    showToast("⚠️ Password must be at least 8 characters with letters and numbers");
    return;
  }

  try {
    const res = await window.api.adminRegister({
      name, mobile, password, company, region
    });
    currentAdminSession = res.admin;
    localStorage.setItem('dailywork_admin_user', JSON.stringify(currentAdminSession));
    document.getElementById('adminSignupDetailsModal').classList.remove('show');
    showToast(`✓ Admin profile created for ${name}!`);
    openAdminPortal();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Registration failed'}`);
  }
}

// --- WORKER PORTAL WIZARD ---
function switchWorkerTab(tab) {
  currentWorkerTab = tab;
  const tabEls = {
    register: document.getElementById('workerTabRegister'),
    availableJobs: document.getElementById('workerTabAvailableJobs'),
    myWork: document.getElementById('workerTabMyWork'),
    attendance: document.getElementById('workerTabAttendance'),
    wages: document.getElementById('workerTabWages'),
    messages: document.getElementById('workerTabMessages'),
    complaints: document.getElementById('workerTabComplaints')
  };

  document.querySelectorAll('.worker-tab-btn').forEach(b => {
    const dt = b.getAttribute('data-tab');
    b.classList.toggle('active', dt === tab);
  });

  Object.entries(tabEls).forEach(([k, el]) => {
    if (el) el.style.display = (k === tab) ? 'block' : 'none';
  });

  if (tab === 'availableJobs') {
    loadAvailableJobsForWorker();
  } else if (tab === 'myWork') {
    loadWorkerMyWork();
  } else if (tab === 'attendance') {
    loadWorkerAttendancePage();
  } else if (tab === 'wages') {
    loadWorkerWagesPage();
  } else if (tab === 'messages') {
    loadChatWorkspace('worker');
  } else if (tab === 'complaints') {
    loadUserComplaints('worker');
  }
}

function goToWorkerStep(n) {
  if (n > currentWorkerStep) {
    if (currentWorkerStep === 1) {
      const nameVal = getVal('fullName');
      const mobDigits = getVal('mobile').replace(/\D/g, '');
      const pinVal = getVal('pin');
      if (!nameVal || mobDigits.length < 10) {
        showToast(t('val.nameMobile'));
        return;
      }
      if (pinVal && !/^\d{6}$/.test(pinVal)) {
        showToast(t('val.pincode'));
        return;
      }
    }
    if (currentWorkerStep === 2) {
      const cat = getVal('primaryCategory');
      const wageNum = Number(document.getElementById('wageSlider')?.value || 0);
      if (!cat || !wageNum || wageNum <= 0) {
        showToast(t('val.tradeWage'));
        return;
      }
    }
  }
  if (n === 5) buildWorkerReview();
  document.querySelectorAll('#workerPortalView .pane').forEach(p => p.classList.remove('active'));
  const targetPane = document.getElementById('pane' + n);
  if (targetPane) targetPane.classList.add('active');
  currentWorkerStep = n;
  updateWorkerStepsUI(n);
  window.scrollTo({ top: 120, behavior: 'smooth' });
}

function updateWorkerStepsUI(n) {
  for (let i = 1; i <= 5; i++) {
    const el = document.getElementById('s' + i);
    if (!el) continue;
    el.classList.remove('active', 'done');
    if (i < n) el.classList.add('done');
    else if (i === n) el.classList.add('active');

    if (i < 5) {
      const ln = document.getElementById('l' + i);
      if (ln) ln.classList.toggle('done', i < n);
    }
  }
}

function toggleSkill(el) { el.classList.toggle('selected'); }
function toggleDay(el) { el.classList.toggle('selected'); }
function toggleLangChip(el) { el.classList.toggle('active'); }

function pickRadioChip(group, el) {
  document.querySelectorAll('#' + group + ' .radio-chip').forEach(c => c.classList.remove('active'));
  el.classList.add('active');
  if (group === 'radiusChips' || group === 'adminRadiusChips') {
    const disp = document.getElementById('radiusDisplay');
    if (disp) disp.textContent = el.textContent;
  }
}

function updateWage(val) {
  document.getElementById('wageVal').textContent = '₹' + val;
}

function handlePhotoUpload(input) {
  if (input.files && input.files[0]) {
    document.getElementById('photoIcon').textContent = '✅';
    document.getElementById('photoText').innerHTML = 'Photo uploaded: <span>' + escapeHtml(input.files[0].name) + '</span>';
  }
}

function buildWorkerReview() {
  const skills = [...document.querySelectorAll('#skillTags .skill-tag.selected')].map(e => e.textContent.trim()).join(', ') || '—';
  const days = [...document.querySelectorAll('#dayGrid .day-btn.selected')].map(e => e.textContent.trim()).join(', ') || '—';
  const langs = [...document.querySelectorAll('#languages .radio-chip.active')].map(e => e.textContent.trim()).join(', ') || '—';
  const workMode = document.querySelector('#workMode .radio-chip.active')?.textContent.trim() || '—';
  const travel = document.querySelector('#travel .radio-chip.active')?.textContent.trim() || '—';
  const tools = document.querySelector('#tools .radio-chip.active')?.textContent.trim() || '—';
  const availStatus = document.querySelector('#availabilityStatusChips .radio-chip.active')?.textContent.trim() || 'Available';

  const items = [
    { label: t('p1.name'), val: getVal('fullName') || '—' },
    { label: t('p1.mobile'), val: getVal('mobile') || '—' },
    { label: t('p1.age'), val: getVal('age') || '—' },
    { label: t('p1.gender'), val: getVal('gender') || '—' },
    { label: t('p1.address'), val: getVal('address') || '—', wide: true },
    { label: t('p2.primary'), val: getVal('primaryCategory') || '—', wide: true },
    { label: t('p2.additional'), val: skills, wide: true },
    { label: t('p2.mode'), val: workMode },
    { label: t('p2.wage'), val: document.getElementById('wageVal').textContent },
    { label: t('p3.years'), val: getVal('experience') || '—' },
    { label: t('p3.employer'), val: getVal('lastEmployer') || '—' },
    { label: t('p3.workdesc'), val: getVal('workDesc') || '—', wide: true },
    { label: t('p3.education'), val: getVal('education') || '—' },
    { label: t('p3.certs'), val: getVal('certs') || '—' },
    { label: t('p3.langs'), val: langs },
    { label: t('p4.days'), val: days, wide: true },
    { label: t('p4.start'), val: (getVal('startTime') || '8:00 AM') + ' – ' + (getVal('endTime') || '6:00 PM') },
    { label: t('p4.travel'), val: travel },
    { label: t('p4.tools'), val: tools },
    { label: 'Availability Status', val: availStatus }
  ];

  document.getElementById('reviewGrid').innerHTML = items.map(i =>
    `<div class="review-item ${i.wide ? 'wide' : ''}">
      <div class="r-label">${escapeHtml(i.label)}</div>
      <div class="r-val">${escapeHtml(i.val)}</div>
    </div>`
  ).join('');
}

function getVal(id) {
  const el = document.getElementById(id);
  return el ? el.value.trim() : '';
}

async function submitWorkerRegistration() {
  if (!document.getElementById('consent').checked) {
    showToast("⚠️ Please accept the terms to complete registration");
    return;
  }

  const prefRad = document.querySelector('#workerPrefRadiusChips .radio-chip.active')?.dataset.km || 10;
  const workerData = {
    name: getVal('fullName'),
    mobile: getVal('mobile'),
    age: parseInt(getVal('age')) || null,
    gender: getVal('gender'),
    address: getVal('address'),
    pincode: getVal('pin'),
    aadhar: getVal('aadhar'),
    primary_category: getVal('primaryCategory'),
    skills: [...document.querySelectorAll('#skillTags .skill-tag.selected')].map(e => e.textContent.trim()),
    work_mode: document.querySelector('#workMode .radio-chip.active')?.textContent.trim(),
    wage: document.getElementById('wageVal').textContent,
    experience: getVal('experience'),
    last_employer: getVal('lastEmployer'),
    prev_location: getVal('prevLocation'),
    work_desc: getVal('workDesc'),
    projects: getVal('projects'),
    education: getVal('education'),
    certs: getVal('certs'),
    languages: [...document.querySelectorAll('#languages .radio-chip.active')].map(e => e.textContent.trim()),
    available_days: [...document.querySelectorAll('#dayGrid .day-btn.selected')].map(e => e.textContent.trim()),
    start_time: getVal('startTime'),
    end_time: getVal('endTime'),
    travel: document.querySelector('#travel .radio-chip.active')?.textContent.trim(),
    tools: document.querySelector('#tools .radio-chip.active')?.textContent.trim(),
    availability_status: document.querySelector('#availabilityStatusChips .radio-chip.active')?.textContent.trim() || 'Available',
    preferred_radius_km: Number(prefRad),
    sms_notifications_consent: Boolean(document.getElementById('workerSmsConsent')?.checked),
    whatsapp_notifications_consent: Boolean(document.getElementById('workerWhatsappConsent')?.checked),
    emergency_contact: getVal('emergContact')
  };

  if (workerGpsCoords) {
    workerData.latitude = workerGpsCoords.lat;
    workerData.longitude = workerGpsCoords.lng;
    workerData.gps_consent = true;
  }

  if (!workerData.name || !workerData.mobile) {
    showToast("⚠️ Full name and mobile are required");
    goToWorkerStep(1);
    return;
  }

  const btn = document.getElementById('submitRegBtn');
  btn.disabled = true;
  btn.textContent = "Saving...";

  try {
    const isEditing = Boolean(currentWorkerSession && currentWorkerSession.id);
    const res = isEditing
      ? await window.api.updateWorker(currentWorkerSession.id, workerData)
      : await window.api.registerWorker(workerData);
    const workerId = res.worker.id;

    document.getElementById('workerIdDisplay').textContent = workerId;
    currentWorkerSession = { ...res.worker, mobile: res.worker.mobile, worker: res.worker };
    localStorage.setItem('dailywork_worker_user', JSON.stringify(currentWorkerSession));

    document.querySelectorAll('#workerPortalView .pane').forEach(p => p.classList.remove('active'));
    document.getElementById('paneSuccess').classList.add('active');
    document.querySelectorAll('#workerPortalView .step-item').forEach(s => s.classList.add('done'));
    document.querySelectorAll('#workerPortalView .step-line').forEach(l => l.classList.add('done'));

    showToast(isEditing ? `✓ Profile updated (${workerId})` : `✓ Worker Registered: ${workerId}`);
    loadWorkerHeroStats();
    window.scrollTo({ top: 100, behavior: 'smooth' });
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Registration failed'}`);
  } finally {
    btn.disabled = false;
    btn.textContent = currentWorkerSession?.id ? '✓ Save Profile Changes' : `✓ ${t('btn.submit')}`;
  }
}

// --- WORKER AVAILABLE JOBS (LOCATION + RADIUS + SKILL SEARCH) ---
async function loadAvailableJobsForWorker() {
  const container = document.getElementById('availableJobsList');
  if (!container) return;
  container.innerHTML = `<div style="text-align:center;padding:40px;color:var(--muted)">${escapeHtml(t('jobs.loading'))}</div>`;

  const q = document.getElementById('workerJobSearch')?.value.trim() || '';
  const location = document.getElementById('workerJobLocationFilter')?.value.trim() || '';
  const skill = document.getElementById('workerJobSkillFilter')?.value || '';
  const radius_km = document.getElementById('workerJobRadiusFilter')?.value || '';

  const filters = { q, location, skill, radius_km };
  if (workerGpsCoords && !location) {
    filters.lat = workerGpsCoords.lat;
    filters.lng = workerGpsCoords.lng;
  }

  try {
    const jobs = await window.api.getJobs(filters);
    const openJobs = jobs.filter(j => j.status !== 'closed');
    if (!openJobs.length) {
      container.innerHTML = `<div style="text-align:center;padding:40px;color:var(--muted)">${t('jobs.empty')}</div>`;
      return;
    }

    let appByJob = new Map();
    if (currentWorkerSession && currentWorkerSession.id) {
      try {
        const myApps = await window.api.getWorkerApplications(currentWorkerSession.id);
        (myApps || []).forEach(a => appByJob.set(a.job_id, a));
      } catch (e) {
        // Ignore if new worker has no applications yet
      }
    }

    container.innerHTML = openJobs.map(j => {
      const existingApp = appByJob.get(j.id);
      const safeId = escapeHtml(j.id);
      const title = escapeHtml(j.job_title || j.work_type);
      const reqSkills = Array.isArray(j.required_skills) && j.required_skills.length
        ? j.required_skills.map(s => `<span class="job-pill">${escapeHtml(s)}</span>`).join('')
        : `<span class="job-pill">${escapeHtml(j.work_type)}</span>`;
      const empLabel = escapeHtml(j.employer?.company || j.employer?.name || 'Verified Employer');
      const empVerified = j.employer?.is_verified ? `<span class="att-badge-ok" style="margin-left:6px">✓ Verified</span>` : '';
      const empRatingsCount = Number(j.employer?.total_ratings || 0);
      const empRatingAvg = Number(j.employer?.rating_avg || 0);
      const empRatingTag = empRatingsCount > 0
        ? ` · <span style="color:var(--accent);font-weight:600">★ ${empRatingAvg.toFixed(1)} (${empRatingsCount})</span>`
        : '';
      const isCompleted = j.status === 'completed';
      const accepted = Number(j.accepted_count || 0);
      const totalSlots = Number(j.worker_count || 1);
      const remaining = Math.max(0, totalSlots - accepted);
      const isFull = accepted >= totalSlots;

      const distBadgeHtml = (j.distance_km !== null && j.distance_km !== undefined)
        ? `<span class="dist-badge">📍 ${Number(j.distance_km)} km away</span>`
        : `<span class="job-pill">📡 ${escapeHtml(j.radius || '10 km')}</span>`;

      let actionHtml = `<button class="btn-primary" style="padding:10px 22px;font-size:0.88rem" onclick="applyToJob('${safeId}')">${t('btn.apply')}</button>`;
      if (existingApp) {
        actionHtml = `<span class="status-pill status-open" style="padding:8px 16px">${escapeHtml(existingApp.status)}</span>`;
      } else if (isCompleted) {
        actionHtml = `<span class="status-pill" style="padding:8px 16px">Completed</span>`;
      } else if (isFull) {
        actionHtml = `<span class="status-pill" style="padding:8px 16px">${escapeHtml(t('jobs.filled'))}</span>`;
      }

      const vacancyText = remaining > 0
        ? `${remaining}/${totalSlots} ${escapeHtml(t('jobs.openSlots'))}`
        : `${accepted}/${totalSlots} ${escapeHtml(t('jobs.filled'))}`;

      return `
      <div class="job-item-card">
        <div style="display:flex;align-items:flex-start;gap:16px;flex:1">
          <div class="job-icon-box">${escapeHtml(j.icon || '🏗')}</div>
          <div class="job-info-col">
            <div class="job-headline">
              ${title}
              <span class="status-pill ${j.status === 'live' ? 'status-live' : 'status-open'}">${escapeHtml(j.status)}</span>
              ${distBadgeHtml}
            </div>
            <div class="job-subline">
              🏢 <strong>${empLabel}</strong>${empVerified}${empRatingTag} · 📍 ${escapeHtml(j.site_address)} (${escapeHtml(j.district || j.pincode || 'Local')})
            </div>
            <div class="job-subline" style="margin-top:2px">
              📅 ${escapeHtml(j.work_date)} · 🕗 ${escapeHtml(j.working_hours || j.start_time)}
            </div>
            ${j.job_desc ? `<div style="font-size:0.82rem;color:var(--muted);margin-top:6px">${escapeHtml(j.job_desc)}</div>` : ''}
            <div class="job-pills-row" style="margin-top:8px">
              ${reqSkills}
              <span class="job-pill">👷 ${vacancyText} (${Number(j.registered_count || 0)} applied)</span>
            </div>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
          <div style="text-align:right">
            <div class="job-wage-badge">₹${escapeHtml(j.daily_wage)}/day</div>
            <div style="font-size:0.75rem;color:var(--muted)">Guaranteed Daily Pay</div>
          </div>
          ${actionHtml}
          <button type="button" class="btn-secondary" style="padding:8px 12px;font-size:0.78rem" onclick="openComplaintPrefill('worker', 'Fake Job', '${safeId}')">⚖️ Report</button>
        </div>
      </div>
    `;
    }).join('');
  } catch (err) {
    container.innerHTML = `<div style="text-align:center;padding:40px;color:var(--danger)">Error loading jobs. Please try again.</div>`;
  }
}

async function applyToJob(jobId) {
  if (!currentWorkerSession || !currentWorkerSession.id) {
    showToast("⚠️ Please complete your worker registration first to apply");
    switchWorkerTab('register');
    return;
  }

  try {
    const res = await window.api.applyJob(jobId, currentWorkerSession.id);
    if (res.already_applied) {
      showToast(`ℹ️ Already applied (Status: ${res.status})`);
    } else {
      showToast("✓ Application submitted with status: Applied!");
    }
    loadAvailableJobsForWorker();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not apply for job'}`);
  }
}

async function loadWorkerMyWork() {
  const invContainer = document.getElementById('workerInvitationsList');
  const appsContainer = document.getElementById('workerApplicationsHistoryList');
  const histContainer = document.getElementById('workerCompletedHistoryList');
  if (!appsContainer || !histContainer) return;

  if (!currentWorkerSession || !currentWorkerSession.id) {
    if (invContainer) invContainer.innerHTML = '';
    appsContainer.innerHTML = `<div style="text-align:center;padding:30px;color:var(--muted)">Complete your profile registration first to view invitations, applications, and work history.</div>`;
    histContainer.innerHTML = '';
    return;
  }

  try {
    const [data, invites] = await Promise.all([
      window.api.getWorkerHistory(currentWorkerSession.id),
      window.api.getWorkerInvitations(currentWorkerSession.id).catch(() => [])
    ]);

    if (invContainer) {
      if (!invites || !invites.length) {
        invContainer.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">No employer job invitations right now.</div>`;
      } else {
        invContainer.innerHTML = invites.map(inv => {
          const pending = inv.status === 'Pending';
          const distHtml = (inv.distance_km !== null && inv.distance_km !== undefined) ? ` · <span class="dist-badge">📍 ${Number(inv.distance_km)} km away</span>` : '';
          return `
          <div class="job-item-card">
            <div>
              <div class="job-headline">${escapeHtml(inv.job_title)} <span class="status-pill ${inv.status === 'Accepted' ? 'status-live' : 'status-open'}">${escapeHtml(inv.status)}</span></div>
              <div class="job-subline">🏢 ${escapeHtml(inv.employer_company || inv.employer_name || 'Employer')} · 📍 ${escapeHtml(inv.site_address)}${distHtml}</div>
              <div class="job-subline">📅 ${escapeHtml(inv.work_date)} · 🕗 ${escapeHtml(inv.working_hours || inv.start_time)} · ₹${escapeHtml(inv.daily_wage)}/day</div>
              ${inv.message ? `<div style="font-size:0.8rem;color:var(--muted);margin-top:4px">${escapeHtml(inv.message)}</div>` : ''}
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              ${pending
                ? `<button class="confirm-btn" onclick="respondWorkerInvitation(${Number(inv.id)}, 'Accepted')">✓ Accept Invite</button>
                   <button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem;color:var(--danger)" onclick="respondWorkerInvitation(${Number(inv.id)}, 'Declined')">Decline</button>`
                : `<span class="job-pill">${escapeHtml(inv.status)}</span>`}
            </div>
          </div>`;
        }).join('');
      }
    }

    const sum = data.summary || {};
    const setTxt = (id, v) => { const el = document.getElementById(id); if (el) el.textContent = v; };
    setTxt('wStatApplied', sum.applied ?? 0);
    setTxt('wStatAccepted', sum.accepted ?? 0);
    setTxt('wStatCompleted', sum.completed ?? 0);
    setTxt('wStatAvail', currentWorkerSession.availability_status || 'Available');

    const apps = data.applications || [];
    if (!apps.length) {
      appsContainer.innerHTML = `<div style="text-align:center;padding:30px;color:var(--muted)">You haven't applied to any jobs yet.</div>`;
    } else {
      appsContainer.innerHTML = apps.map(a => {
        const canWithdraw = a.status === 'Applied' || a.status === 'Pending';
        const distHtml = (a.distance_km !== null && a.distance_km !== undefined) ? ` · <span class="dist-badge">📍 ${Number(a.distance_km)} km</span>` : '';
        const chatBtn = a.employer_id
          ? `<button class="btn-secondary" style="padding:7px 12px;font-size:0.78rem" onclick="openPrivateChat('employer','${escapeHtml(a.employer_id)}','${escapeHtml(a.employer_company || a.employer_name || 'Employer')}','${escapeHtml(a.job_id)}','${escapeHtml(a.job_title)}')">💬 Chat</button>`
          : '';
        return `
        <div class="job-item-card">
          <div>
            <div class="job-headline">${escapeHtml(a.job_title)} <span class="status-pill ${a.status === 'Accepted' || a.status === 'Completed' ? 'status-live' : 'status-open'}">${escapeHtml(a.status)}</span></div>
            <div class="job-subline">🏢 ${escapeHtml(a.employer_company || a.employer_name || 'Employer')} · 📍 ${escapeHtml(a.site_address)}${distHtml}</div>
            <div class="job-subline">📅 ${escapeHtml(a.work_date)} · 🕗 ${escapeHtml(a.working_hours)} · ₹${escapeHtml(a.daily_wage)}/day</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
            ${chatBtn}
            ${canWithdraw
              ? `<button class="btn-secondary" style="padding:8px 16px;font-size:0.82rem;color:var(--danger)" onclick="withdrawMyApplication(${Number(a.application_id)})">Withdraw</button>`
              : `<span class="job-pill">Updated</span>`}
          </div>
        </div>
      `;
      }).join('');
    }

    const workHistory = [...(data.accepted_jobs || []), ...(data.completed_jobs || [])];
    if (!workHistory.length) {
      histContainer.innerHTML = `<div style="text-align:center;padding:30px;color:var(--muted)">No accepted or completed jobs yet.</div>`;
    } else {
      histContainer.innerHTML = workHistory.map(w => {
        const empTitle = w.employer_company || w.employer_name || 'Employer';
        const chatBtn = w.employer_id
          ? `<button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem" onclick="openPrivateChat('employer','${escapeHtml(w.employer_id)}','${escapeHtml(empTitle)}','${escapeHtml(w.job_id)}','${escapeHtml(w.job_title)}')">💬 Chat</button>`
          : '';
        const attBtn = (w.status === 'Accepted' || w.status === 'Confirmed')
          ? `<button class="confirm-btn" onclick="openWorkerAttendanceForJob('${escapeHtml(w.job_id)}')">🕒 Attendance</button>`
          : '';
        const rateBtn = (w.status === 'Completed' && w.employer_id)
          ? (w.already_reviewed
              ? `<button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem" onclick="openReviewsListModal('employer','${escapeHtml(w.employer_id)}','${escapeHtml(empTitle)}')">✓ Rated</button>`
              : `<button class="confirm-btn" onclick="openReviewModal('employer','${escapeHtml(w.employer_id)}','${escapeHtml(empTitle)}','${escapeHtml(w.job_id)}','${escapeHtml(w.job_title)}')">⭐ Rate Employer</button>`)
          : '';
        const empVerified = w.employer_verified ? `<span class="att-badge-ok" style="margin-left:6px">✓ Verified</span>` : '';
        const empRating = Number(w.employer_total_ratings || 0) > 0
          ? ` · <button type="button" style="background:none;border:none;color:var(--accent);font-weight:700;cursor:pointer;padding:0" onclick="openReviewsListModal('employer','${escapeHtml(w.employer_id)}','${escapeHtml(empTitle)}')">★ ${Number(w.employer_rating_avg).toFixed(1)} (${Number(w.employer_total_ratings)})</button>`
          : '';
        return `
        <div class="job-item-card">
          <div>
            <div class="job-headline">${escapeHtml(w.job_title)} <span class="status-pill status-live">${escapeHtml(w.status)}</span></div>
            <div class="job-subline">🏢 ${escapeHtml(empTitle)}${empVerified}${empRating} · 📍 ${escapeHtml(w.site_address)}</div>
            <div class="job-subline">📅 ${escapeHtml(w.work_date)} · ₹${escapeHtml(w.daily_wage)}/day</div>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">${chatBtn}${attBtn}${rateBtn}</div>
        </div>
      `;
      }).join('');
    }
  } catch (err) {
    appsContainer.innerHTML = `<div style="text-align:center;padding:30px;color:var(--danger)">Unable to load application history.</div>`;
  }
}

async function respondWorkerInvitation(inviteId, decision) {
  try {
    await window.api.respondInvitation(inviteId, decision);
    showToast(`✓ Invitation ${decision.toLowerCase()}!`);
    loadWorkerMyWork();
    loadAvailableJobsForWorker();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update invitation'}`);
  }
}

async function withdrawMyApplication(appId) {
  try {
    await window.api.withdrawApplication(appId);
    showToast("✓ Application withdrawn");
    loadWorkerMyWork();
    loadAvailableJobsForWorker();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not withdraw application'}`);
  }
}

// --- ADMIN PORTAL CONTROLLER ---
function showAdminPage(pageId, linkEl = null) {
  document.querySelectorAll('.admin-page').forEach(p => p.classList.remove('active'));
  const page = document.getElementById('admin-page-' + pageId);
  if (page) page.classList.add('active');

  document.querySelectorAll('.admin-sidebar .sidebar-link').forEach(l => l.classList.remove('active'));
  if (linkEl) {
    linkEl.classList.add('active');
  } else {
    const matchLink = document.querySelector(`.admin-sidebar .sidebar-link[data-page="${pageId}"]`);
    if (matchLink) matchLink.classList.add('active');
  }

  if (pageId === 'dashboard') loadAdminDashboard();
  if (pageId === 'my-jobs') loadAdminMyJobs();
  if (pageId === 'registered') {
    loadEmployerApplications();
    loadAdminRegisteredWorkers();
  }
  if (pageId === 'live-list') loadAdminLiveList();
  if (pageId === 'attendance') loadAdminAttendancePage();
  if (pageId === 'wages') loadAdminWagesPage();
  if (pageId === 'messages') loadChatWorkspace('employer');
  if (pageId === 'complaints') loadUserComplaints('employer');
  if (pageId === 'settings') loadAdminSettings();

  window.scrollTo({ top: 0, behavior: 'smooth' });
}

async function loadAdminDashboard() {
  try {
    const stats = await window.api.getStats('employer');
    document.getElementById('dashActiveJobs').textContent = stats.active_jobs ?? 0;
    document.getElementById('dashWorkersReg').textContent = stats.total_workers ?? 0;
    document.getElementById('dashActiveRegions').textContent = stats.active_regions ?? 0;
    document.getElementById('sidebarRegCount').textContent = stats.total_workers ?? 0;

    const nextHoursEl = document.getElementById('dashNextJobHours');
    if (nextHoursEl) {
      nextHoursEl.textContent = stats.hours_to_next_job !== null && stats.hours_to_next_job !== undefined
        ? stats.hours_to_next_job
        : '—';
    }

    const badgeJobs = document.getElementById('badgeActiveJobs');
    if (badgeJobs) badgeJobs.textContent = `${stats.active_jobs ?? 0} active · ${stats.completed_jobs ?? 0} done`;
    const badgeConf = document.getElementById('badgeConfirmedWorkers');
    if (badgeConf) badgeConf.textContent = `${stats.accepted_applications ?? stats.confirmed_assignments ?? 0} accepted`;
    const badgeRegions = document.getElementById('badgeActiveRegions');
    if (badgeRegions) badgeRegions.textContent = `${stats.active_regions ?? 0} districts`;
    const badgePending = document.getElementById('badgePendingApps');
    if (badgePending) badgePending.textContent = `${stats.pending_applications ?? 0} pending`;

    const navNotifEl = document.getElementById('navNotifCount');
    if (navNotifEl) {
      const unread = stats.unread_admin_notifications ?? 0;
      navNotifEl.textContent = unread;
      if (unread > 0) navNotifEl.classList.add('active');
      else navNotifEl.classList.remove('active');
    }

    const regWindowEl = document.getElementById('regWindowTime');
    if (regWindowEl) regWindowEl.textContent = stats.next_job_at || 'No upcoming shift';
    const regRadiusEl = document.getElementById('regWindowRadius');
    if (regRadiusEl) {
      regRadiusEl.textContent = stats.next_job_radius
        ? `Within ${stats.next_job_radius} radius`
        : 'Post a job to start tracking';
    }
    startAdminCountdown(stats.seconds_to_next_job || 0);

    const jobs = await window.api.getJobs({ mine: true });
    const container = document.getElementById('dashboardJobsContainer');
    if (!container) return;

    if (!jobs.length) {
      container.innerHTML = `<div style="text-align:center;padding:36px;color:var(--muted);background:var(--surface);border-radius:14px">No jobs posted yet. Click <strong>"+ Post New Job"</strong> to publish a real job.</div>`;
      return;
    }

    container.innerHTML = jobs.slice(0, 3).map(j => `
      <div class="job-card">
        <div style="display:flex;align-items:center;gap:14px">
          <div class="job-icon-box">${escapeHtml(j.icon || '🏗')}</div>
          <div>
            <div style="font-family:'Syne',sans-serif;font-weight:700;font-size:1rem">${escapeHtml(j.job_title || j.work_type)}</div>
            <div style="font-size:0.8rem;color:var(--muted);margin-top:3px">
              📅 ${escapeHtml(j.work_date)} · 🕗 ${escapeHtml(j.working_hours || j.start_time)} · 👷 <strong>${Number(j.accepted_count || 0)}/${Number(j.worker_count || 0)} accepted</strong>
            </div>
            <div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap">
              <span class="job-pill">📍 ${escapeHtml(j.district || j.site_address || 'Local Area')}</span>
              <span class="job-pill">📡 ${escapeHtml(j.radius || '10 km')}</span>
              <span class="job-pill">₹${escapeHtml(j.daily_wage)}/day</span>
            </div>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:10px">
          <span class="status-pill ${j.status === 'live' ? 'status-live' : 'status-open'}">${escapeHtml(j.status)}</span>
          <button class="btn-secondary" style="padding:7px 16px;font-size:0.82rem" onclick="viewApplicantsForJob('${escapeHtml(j.id)}')">View Applicants</button>
        </div>
      </div>
    `).join('');
  } catch (err) {
    console.error(err);
  }
}

// Post Job 3-step Wizard
function goAdminJobStep(n) {
  if (n > currentAdminStep) {
    if (currentAdminStep === 1) {
      const workDate = getVal('workDate');
      const wageVal = Number(getVal('wageOffer'));
      if (!workDate || !wageVal || wageVal < 200 || wageVal > 5000) {
        showToast(t('val.jobStep1'));
        return;
      }
    }
    if (currentAdminStep === 2) {
      const addr = getVal('siteAddr');
      const pin = getVal('sitePincode');
      if (!addr || !/^\d{6}$/.test(pin)) {
        showToast(t('val.jobStep2'));
        return;
      }
    }
  }
  if (n === 3) buildAdminJobReview();
  for (let i = 1; i <= 3; i++) {
    const stepPane = document.getElementById('adminJStep' + i);
    if (stepPane) stepPane.style.display = i === n ? 'block' : 'none';

    const circle = document.getElementById('ajs' + i)?.querySelector('.step-circle');
    const label = document.getElementById('ajs' + i)?.querySelector('div:last-child');
    if (circle) {
      if (i < n) { circle.style.background = 'var(--accent2)'; circle.style.borderColor = 'var(--accent2)'; circle.style.color = '#0d0f0e'; }
      else if (i === n) { circle.style.background = 'var(--accent)'; circle.style.borderColor = 'var(--accent)'; circle.style.color = '#0d0f0e'; }
      else { circle.style.background = 'transparent'; circle.style.borderColor = 'var(--border)'; circle.style.color = 'var(--muted)'; }
    }
    if (label) label.style.color = i === n ? 'var(--accent)' : (i < n ? 'var(--accent2)' : 'var(--muted)');
  }
  currentAdminStep = n;
  window.scrollTo({ top: 100, behavior: 'smooth' });
}

function selectAdminJobTypeChip(el) {
  document.querySelectorAll('#adminJobTypeChips .type-chip').forEach(c => c.classList.remove('selected'));
  el.classList.add('selected');
}

function changeAdminWorkerCount(delta) {
  currentWorkerCount = Math.max(1, Math.min(50, currentWorkerCount + delta));
  document.getElementById('adminWorkerCount').textContent = currentWorkerCount;
}

function buildAdminJobReview() {
  const type = document.querySelector('#adminJobTypeChips .type-chip.selected')?.dataset.t || 'Construction & Building';
  const title = getVal('jobTitle') || type;
  const reqSkills = [...document.querySelectorAll('#adminJobReqSkills .skill-tag.selected')].map(s => s.textContent.trim()).join(', ') || type;
  const radius = document.querySelector('#adminRadiusChips .radio-chip.active')?.textContent.trim() || '10 km';
  const level = document.querySelector('#adminSkillLevel .radio-chip.active')?.textContent.trim() || 'Any';
  const date = getVal('workDate');
  const start = getVal('workStart') || '8:00 AM';
  const dur = getVal('workDur') || 'Full day (8 hrs)';
  const hours = getVal('workingHours') || `${start} (${dur})`;
  const wage = getVal('wageOffer');
  const addr = getVal('siteAddr');
  const district = getVal('siteDistrict');
  const desc = getVal('jobDesc') || '—';

  const items = [
    { l: 'Job Title', v: title, wide: true },
    { l: t('pj.cat'), v: type },
    { l: t('pj.count'), v: `${currentWorkerCount} workers` },
    { l: 'Required Skills', v: reqSkills, wide: true },
    { l: t('pj.skill'), v: level },
    { l: t('pj.date'), v: date || '—' },
    { l: 'Working Hours', v: hours },
    { l: t('pj.wage'), v: wage ? `₹${wage}` : '—' },
    { l: t('pj.site'), v: addr || '—', wide: true },
    { l: t('pj.district'), v: district || '—' },
    { l: t('pj.radius'), v: radius },
    { l: t('pj.desc'), v: desc, wide: true }
  ];

  document.getElementById('adminJobReviewGrid').innerHTML = items.map(i =>
    `<div style="background:var(--surface);border-radius:12px;padding:14px;${i.wide ? 'grid-column:1/-1' : ''}">
      <div style="font-size:0.7rem;text-transform:uppercase;letter-spacing:0.5px;color:var(--muted);margin-bottom:4px">${escapeHtml(i.l)}</div>
      <div style="font-weight:600;font-size:0.92rem;color:var(--text)">${escapeHtml(i.v)}</div>
    </div>`
  ).join('');
}

async function verifyAdminSiteLocation() {
  const addr = getVal('siteAddr');
  const pincode = getVal('sitePincode');
  const district = getVal('siteDistrict');
  const landmark = getVal('siteLandmark');
  const statusEl = document.getElementById('adminSiteGeoStatus');

  if (!addr && !pincode && !district) {
    showToast('⚠️ Enter site address, pincode, or district first');
    return;
  }

  try {
    const res = await window.api.geocodeAddress({ address: addr, pincode, district, landmark });
    if (res && res.found) {
      adminJobCoords = { lat: res.latitude, lng: res.longitude, provider: res.provider };
      if (statusEl) {
        statusEl.textContent = `✓ Verified (${res.latitude}, ${res.longitude} · ${res.provider})`;
        statusEl.style.color = 'var(--accent2)';
      }
      showToast(`📍 Site location verified (${res.formatted_address || res.provider})`);
    } else {
      adminJobCoords = null;
      if (statusEl) {
        statusEl.textContent = 'Could not geocode — try adding Pincode or District';
        statusEl.style.color = 'var(--accent3)';
      }
    }
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Geocoding failed'}`);
  }
}

let isSubmittingJob = false;

async function submitAdminJob() {
  if (isSubmittingJob) return;

  if (!document.getElementById('adminJobConsent').checked) {
    showToast("⚠️ Please accept the contractor terms of engagement");
    return;
  }

  const wageVal = Number(getVal('wageOffer'));
  if (!getVal('workDate') || !wageVal || wageVal < 200) {
    showToast(t('val.jobStep1'));
    goAdminJobStep(1);
    return;
  }
  if (!getVal('siteAddr')) {
    showToast(t('val.jobStep2'));
    goAdminJobStep(2);
    return;
  }

  const workType = document.querySelector('#adminJobTypeChips .type-chip.selected')?.dataset.t || 'Construction & Building';
  const reqSkills = [...document.querySelectorAll('#adminJobReqSkills .skill-tag.selected')].map(s => s.textContent.trim());
  const jobPayload = {
    job_title: getVal('jobTitle') || workType,
    work_type: workType,
    required_skills: reqSkills.length ? reqSkills : [workType],
    worker_count: currentWorkerCount,
    skill_level: document.querySelector('#adminSkillLevel .radio-chip.active')?.textContent.trim() || 'Any',
    work_date: getVal('workDate'),
    start_time: getVal('workStart'),
    duration: getVal('workDur'),
    working_hours: getVal('workingHours') || `${getVal('workStart')} (${getVal('workDur')})`,
    daily_wage: String(wageVal),
    job_desc: getVal('jobDesc'),
    special_req: getVal('specialReq'),
    site_address: getVal('siteAddr'),
    pincode: getVal('sitePincode'),
    landmark: getVal('siteLandmark'),
    district: getVal('siteDistrict'),
    radius: document.querySelector('#adminRadiusChips .radio-chip.active')?.textContent.trim() || '10 km'
  };
  if (adminJobCoords) {
    jobPayload.latitude = adminJobCoords.lat;
    jobPayload.longitude = adminJobCoords.lng;
    jobPayload.geocoded_source = adminJobCoords.provider;
  }

  isSubmittingJob = true;
  const submitBtn = document.querySelector('#adminJStep3 .btn-primary');
  if (submitBtn) submitBtn.disabled = true;
  try {
    const res = await window.api.postJob(jobPayload);
    adminJobCoords = null;
    document.getElementById('postedJobIdDisplay').textContent = res.job.id;
    document.getElementById('adminSuccessModal').classList.add('show');
    if (res.duplicate) {
      showToast(`ℹ️ Existing job kept (${res.job.id}) — duplicate prevented`);
    } else {
      const notified = Number(res.job.matched_workers_notified || 0);
      showToast(`✓ Job posted (${res.job.id}) — ${notified} matching local workers notified`);
    }
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Error posting job'}`);
  } finally {
    isSubmittingJob = false;
    if (submitBtn) submitBtn.disabled = false;
  }
}

function closeAdminSuccessModal(postAnother = false) {
  document.getElementById('adminSuccessModal').classList.remove('show');
  if (postAnother) {
    goAdminJobStep(1);
  } else {
    showAdminPage('my-jobs');
  }
}

let cachedEmployerJobs = [];

async function loadAdminMyJobs() {
  const container = document.getElementById('myJobsList');
  if (!container) return;
  container.innerHTML = `<div style="text-align:center;padding:36px;color:var(--muted)">Loading your job posts...</div>`;

  try {
    const jobs = await window.api.getJobs({ mine: true });
    cachedEmployerJobs = jobs;
    if (!jobs.length) {
      container.innerHTML = `<div style="text-align:center;padding:40px;color:var(--muted)">No job requests posted yet. Click "+ Post New" to create one!</div>`;
      return;
    }

    container.innerHTML = jobs.map(j => {
      const nextStatus = j.status === 'live' ? 'open' : 'live';
      const toggleLabel = j.status === 'live' ? 'Pause Live' : 'Set Live';
      const safeId = escapeHtml(j.id);
      const isCompleted = j.status === 'completed';
      const skillsHtml = Array.isArray(j.required_skills)
        ? j.required_skills.map(s => `<span class="job-pill">${escapeHtml(s)}</span>`).join('')
        : '';
      return `
      <div class="job-card">
        <div style="display:flex;align-items:center;gap:16px">
          <div class="job-icon-box">${escapeHtml(j.icon || '🏗')}</div>
          <div>
            <div style="font-family:'Syne',sans-serif;font-weight:700;font-size:1.05rem">
              ${escapeHtml(j.job_title || j.work_type)} — <span style="color:var(--accent)">${Number(j.accepted_count || 0)}/${Number(j.worker_count || 0)} accepted</span>
            </div>
            <div style="font-size:0.82rem;color:var(--muted);margin-top:3px">
              📅 ${escapeHtml(j.work_date)} · 🕗 ${escapeHtml(j.working_hours || j.start_time)} · ₹${escapeHtml(j.daily_wage)}/day
            </div>
            <div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap">
              <span class="job-pill">📍 ${escapeHtml(j.site_address)}</span>
              <span class="job-pill">📡 ${escapeHtml(j.radius || '10 km')}</span>
              ${skillsHtml}
              <span class="job-pill">👷 ${Number(j.registered_count || 0)} applicants</span>
            </div>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
          <span class="status-pill ${j.status === 'live' || isCompleted ? 'status-live' : 'status-open'}">${escapeHtml(j.status)}</span>
          <button class="confirm-btn" onclick="viewApplicantsForJob('${safeId}')">Applicants</button>
          ${!isCompleted ? `<button class="btn-secondary" style="padding:7px 12px;font-size:0.78rem" onclick="openEditJobModal('${safeId}')">Edit</button>` : ''}
          ${!isCompleted ? `<button class="btn-secondary" style="padding:7px 12px;font-size:0.78rem;color:var(--accent2)" onclick="completeAdminJob('${safeId}')">Complete</button>` : ''}
          ${!isCompleted ? `<button class="btn-secondary" style="padding:7px 12px;font-size:0.78rem" onclick="toggleAdminJobStatus('${safeId}', '${nextStatus}')">${toggleLabel}</button>` : ''}
          <button class="btn-secondary" style="padding:7px 12px;font-size:0.78rem;color:var(--danger);border-color:rgba(255,77,77,0.3)" onclick="deleteAdminJob('${safeId}')">Delete</button>
        </div>
      </div>
    `;
    }).join('');
  } catch (err) {
    container.innerHTML = `<div style="text-align:center;padding:36px;color:var(--danger)">Unable to load your job posts. Please try again.</div>`;
  }
}

function viewApplicantsForJob(jobId) {
  showAdminPage('registered');
  setTimeout(() => {
    const sel = document.getElementById('filterAppJobSelect');
    if (sel) sel.value = jobId;
    const invSel = document.getElementById('inviteTargetJobSelect');
    if (invSel) invSel.value = jobId;
    loadEmployerApplications();
    loadAdminRegisteredWorkers();
  }, 50);
}

function openEditJobModal(jobId) {
  const job = cachedEmployerJobs.find(j => j.id === jobId);
  if (!job) return;
  document.getElementById('editJobId').value = job.id;
  document.getElementById('editJobTitle').value = job.job_title || job.work_type || '';
  document.getElementById('editJobWorkersCount').value = job.worker_count || 1;
  document.getElementById('editJobWage').value = parseInt(String(job.daily_wage || '500').replace(/[^\d]/g, ''), 10) || 500;
  document.getElementById('editJobDate').value = job.work_date || '';
  document.getElementById('editJobHours').value = job.working_hours || job.start_time || '';
  document.getElementById('editJobAddress').value = job.site_address || '';
  document.getElementById('editJobSkills').value = Array.isArray(job.required_skills) ? job.required_skills.join(', ') : '';
  document.getElementById('editJobModal').classList.add('show');
}

function closeEditJobModal() {
  document.getElementById('editJobModal')?.classList.remove('show');
}

async function saveEditedJob() {
  const jobId = document.getElementById('editJobId').value;
  if (!jobId) return;
  try {
    await window.api.updateJob(jobId, {
      job_title: document.getElementById('editJobTitle').value.trim(),
      worker_count: parseInt(document.getElementById('editJobWorkersCount').value, 10) || 1,
      daily_wage: document.getElementById('editJobWage').value.trim(),
      work_date: document.getElementById('editJobDate').value,
      working_hours: document.getElementById('editJobHours').value.trim(),
      site_address: document.getElementById('editJobAddress').value.trim(),
      required_skills: document.getElementById('editJobSkills').value.split(',').map(s => s.trim()).filter(Boolean)
    });
    closeEditJobModal();
    showToast(`✓ Job ${jobId} updated (applicants notified of any schedule changes)`);
    loadAdminMyJobs();
    loadAdminDashboard();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update job'}`);
  }
}

async function completeAdminJob(jobId) {
  try {
    const res = await window.api.completeJob(jobId);
    showToast(`✓ Job marked Completed (${res.completed_workers || 0} worker shifts completed)`);
    loadAdminMyJobs();
    loadAdminDashboard();
    loadEmployerApplications();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not complete job'}`);
  }
}

async function toggleAdminJobStatus(jobId, newStatus) {
  try {
    await window.api.updateJob(jobId, { status: newStatus });
    showToast(`✓ Job ${jobId} updated to ${newStatus}`);
    loadAdminMyJobs();
    loadAdminDashboard();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update job status'}`);
  }
}

async function deleteAdminJob(jobId) {
  try {
    await window.api.deleteJob(jobId);
    showToast(`✓ Job ${jobId} removed`);
    loadAdminMyJobs();
    loadAdminDashboard();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not delete job'}`);
  }
}

async function loadEmployerApplications() {
  const container = document.getElementById('employerApplicationsContainer');
  const jobSelect = document.getElementById('filterAppJobSelect');
  const invJobSelect = document.getElementById('inviteTargetJobSelect');
  if (!container) return;

  try {
    const myJobs = await window.api.getJobs({ mine: true });
    if (jobSelect) {
      const currentVal = jobSelect.value;
      jobSelect.innerHTML = `<option value="">All My Jobs</option>` + myJobs.map(j =>
        `<option value="${escapeHtml(j.id)}">${escapeHtml(j.job_title || j.work_type)} (${Number(j.accepted_count || 0)}/${Number(j.worker_count || 0)})</option>`
      ).join('');
      if (currentVal) jobSelect.value = currentVal;
    }
    if (invJobSelect) {
      const openJobs = myJobs.filter(j => j.status !== 'closed' && j.status !== 'completed');
      const curInv = invJobSelect.value;
      invJobSelect.innerHTML = `<option value="">Select Job for Distance & Invite</option>` + openJobs.map(j =>
        `<option value="${escapeHtml(j.id)}">${escapeHtml(j.job_title || j.work_type)} (${escapeHtml(j.district || j.site_address)})</option>`
      ).join('');
      if (curInv) invJobSelect.value = curInv;
    }

    const jobFilter = jobSelect ? jobSelect.value : '';
    const statusFilter = document.getElementById('filterAppStatusSelect')?.value || '';
    const apps = await window.api.getEmployerApplications(jobFilter, statusFilter);

    if (!apps.length) {
      container.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">No job applications match the selected filters.</div>`;
      return;
    }

    container.innerHTML = apps.map(a => {
      const appId = Number(a.application_id);
      const st = a.application_status;
      const canDecide = st === 'Applied' || st === 'Pending';
      const distBadge = (a.distance_km !== null && a.distance_km !== undefined)
        ? `<span class="dist-badge">📍 ${Number(a.distance_km)} km away</span>`
        : '';
      const vBadge = a.is_verified ? `<span class="att-badge-ok" style="margin-left:6px">✓ Verified</span>` : '';
      const rBadge = Number(a.total_ratings || 0) > 0
        ? ` · <button type="button" style="background:none;border:none;color:var(--accent);font-weight:700;cursor:pointer;padding:0" onclick="openReviewsListModal('worker','${escapeHtml(a.worker_id)}','${escapeHtml(a.name)}')">★ ${Number(a.rating_avg).toFixed(1)} (${Number(a.total_ratings)})</button>`
        : '';
      const rateBtn = (st === 'Completed')
        ? (a.already_reviewed
            ? `<button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem" onclick="openReviewsListModal('worker','${escapeHtml(a.worker_id)}','${escapeHtml(a.name)}')">✓ Rated</button>`
            : `<button class="confirm-btn" onclick="openReviewModal('worker','${escapeHtml(a.worker_id)}','${escapeHtml(a.name)}','${escapeHtml(a.job_id)}','${escapeHtml(a.job_title || a.work_type)}')">⭐ Rate Worker</button>`)
        : '';
      return `
      <div class="job-card">
        <div>
          <div style="font-family:'Syne',sans-serif;font-weight:700;font-size:1rem">
            ${escapeHtml(a.name)} <span style="font-size:0.8rem;color:var(--muted);font-weight:400">(${escapeHtml(a.mobile)})</span>${vBadge}${rBadge}
          </div>
          <div style="font-size:0.82rem;color:var(--muted);margin-top:3px">
            Applied for: <strong>${escapeHtml(a.job_title || a.work_type)}</strong> · ${escapeHtml(a.experience || 'Experienced')} · ${escapeHtml(a.wage || '')}
          </div>
          <div style="display:flex;gap:6px;margin-top:6px;flex-wrap:wrap">
            <span class="job-pill">📅 ${escapeHtml(a.work_date)}</span>
            ${distBadge}
            <span class="job-pill">⚡ ${escapeHtml(a.availability_status || 'Available')}</span>
            <span class="status-pill ${st === 'Accepted' || st === 'Completed' ? 'status-live' : 'status-open'}">${escapeHtml(st)}</span>
          </div>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem" onclick="openPrivateChat('worker','${escapeHtml(a.worker_id)}','${escapeHtml(a.name)}','${escapeHtml(a.job_id)}','${escapeHtml(a.job_title || a.work_type)}')">💬 Chat</button>
          ${canDecide ? `<button class="confirm-btn" onclick="decideEmployerApplication(${appId}, 'Accepted')">✓ Accept</button>` : ''}
          ${canDecide ? `<button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem;color:var(--danger)" onclick="decideEmployerApplication(${appId}, 'Rejected')">Reject</button>` : ''}
          ${st === 'Accepted' ? `<button class="btn-secondary" style="padding:6px 12px;font-size:0.78rem;color:var(--accent2)" onclick="decideEmployerApplication(${appId}, 'Completed')">Mark Done</button>` : ''}
          ${rateBtn}
        </div>
      </div>
      `;
    }).join('');
  } catch (err) {
    container.innerHTML = `<div style="text-align:center;padding:24px;color:var(--danger)">Unable to load applications.</div>`;
  }
}

async function decideEmployerApplication(appId, status) {
  try {
    await window.api.decideApplication(appId, status);
    showToast(`✓ Application marked ${status} (worker notified)`);
    loadEmployerApplications();
    loadAdminDashboard();
    loadAdminMyJobs();
    loadAdminLiveList();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update application'}`);
  }
}

// Registered Workers Table (with server-computed distance & Job Invite)
let cachedWorkers = [];

async function loadAdminRegisteredWorkers() {
  const tbody = document.getElementById('workersTableBody');
  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="8" style="text-align:center;padding:30px;color:var(--muted)">Loading registered workers...</td></tr>`;
  }
  try {
    const q = document.getElementById('workerSearchInput')?.value.trim() || '';
    const trade = document.getElementById('filterTradeSelect')?.value || '';
    const status = document.getElementById('filterStatusSelect')?.value || '';
    const targetJobId = document.getElementById('inviteTargetJobSelect')?.value || '';

    const workers = await window.api.getWorkers(q, trade, status, targetJobId ? { job_id: targetJobId } : {});
    cachedWorkers = workers;
    renderWorkersTable(workers, targetJobId);
  } catch (err) {
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="8" style="text-align:center;padding:30px;color:var(--danger)">Unable to load worker directory.</td></tr>`;
    }
  }
}

function renderWorkersTable(workers, targetJobId = '') {
  const tbody = document.getElementById('workersTableBody');
  if (!tbody) return;

  if (!workers.length) {
    tbody.innerHTML = `<tr><td colspan="8" style="text-align:center;padding:40px;color:var(--muted)">No registered workers found within selected range.</td></tr>`;
    return;
  }

  tbody.innerHTML = workers.map(w => {
    const initials = escapeHtml((w.name || 'W').split(' ').map(n => n[0]).join('').substring(0, 2).toUpperCase());
    const safeId = escapeHtml(w.id);
    const days = Array.isArray(w.available_days) ? escapeHtml(w.available_days.slice(0, 3).join(', ')) : 'Mon–Sat';
    const distLabel = (w.distance_km !== null && w.distance_km !== undefined)
      ? `📍 ${Number(w.distance_km)} km away`
      : `📍 ${escapeHtml(w.address || w.travel || 'Local area')}`;
    const vTag = w.is_verified ? `<span class="att-badge-ok" style="margin-left:5px;font-size:0.68rem">✓ Verified</span>` : '';
    const rTag = Number(w.total_ratings || 0) > 0
      ? ` · <button type="button" style="background:none;border:none;color:var(--accent);font-weight:700;cursor:pointer;padding:0;font-size:0.74rem" onclick="openReviewsListModal('worker','${safeId}','${escapeHtml(w.name)}')">★ ${Number(w.rating_avg).toFixed(1)} (${Number(w.total_ratings)})</button>`
      : '';
    const actionBtn = targetJobId
      ? `<button class="confirm-btn" onclick="inviteWorkerAction('${safeId}', '${escapeHtml(targetJobId)}')">📩 Invite</button>`
      : (w.status === 'Confirmed'
          ? `<span class="confirmed-tag">✓ Confirmed</span>`
          : `<button class="confirm-btn" onclick="confirmWorkerAction('${safeId}')">Confirm</button>`);
    const chatBtn = `<button class="btn-secondary" style="padding:5px 10px;font-size:0.75rem" onclick="openPrivateChat('worker','${safeId}','${escapeHtml(w.name)}','${escapeHtml(targetJobId)}')">💬</button>`;
    return `
      <tr>
        <td>
          <div class="worker-name-cell">
            <div class="worker-avatar">${initials}</div>
            <div>
              <div class="wname">${escapeHtml(w.name)}${vTag}</div>
              <div class="wmobile">${escapeHtml(w.mobile)}${rTag}</div>
            </div>
          </div>
        </td>
        <td>${escapeHtml(w.primary_category)}</td>
        <td>${escapeHtml(w.experience || '1–2 years')}</td>
        <td><span class="dist-badge">${distLabel}</span></td>
        <td style="font-family:'Syne',sans-serif;font-weight:700;color:var(--accent)">${escapeHtml(w.wage || '—')}</td>
        <td>${days}</td>
        <td><span class="status-pill ${w.status === 'Confirmed' ? 'status-filling' : 'status-open'}" style="font-size:0.72rem">${escapeHtml(w.status)}</span></td>
        <td><div style="display:flex;gap:6px;align-items:center">${actionBtn}${chatBtn}</div></td>
      </tr>
    `;
  }).join('');
}

async function inviteWorkerAction(workerId, jobId) {
  try {
    const res = await window.api.inviteWorkerToJob(jobId, workerId);
    if (res.invitation && res.invitation.duplicate) {
      showToast('ℹ️ Pending invitation already exists for this worker.');
    } else {
      showToast('📩 Job invitation sent! Worker notified in real time.');
    }
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not send invitation'}`);
  }
}

async function confirmWorkerAction(workerId) {
  try {
    await window.api.confirmWorkerDirect(workerId);
    showToast("✓ Worker confirmed for site assignment!");
    loadAdminRegisteredWorkers();
    loadAdminDashboard();
    loadAdminLiveList();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Error confirming worker'}`);
  }
}

let cachedLiveRoster = [];

// Live Work List (accepted/hired workers for employer's jobs)
async function loadAdminLiveList() {
  const tbody = document.getElementById('liveTableBody');
  if (!tbody) return;
  tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:30px;color:var(--muted)">Loading live roster...</td></tr>`;

  try {
    const roster = await window.api.getEmployerApplications('', 'Accepted');
    cachedLiveRoster = Array.isArray(roster) ? roster : [];
    if (!cachedLiveRoster.length) {
      tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:40px;color:var(--muted)">No accepted workers on your active job roster yet.</td></tr>`;
      return;
    }

    tbody.innerHTML = cachedLiveRoster.map((w, idx) => {
      const initials = escapeHtml((w.name || 'W').split(' ').map(n => n[0]).join('').substring(0, 2).toUpperCase());
      const distBadge = (w.distance_km !== null && w.distance_km !== undefined)
        ? `📍 ${Number(w.distance_km)} km`
        : `📍 ${escapeHtml(w.site_address || 'Local site')}`;
      return `
        <tr>
          <td style="color:var(--muted);font-family:'Syne',sans-serif;font-weight:700">${String(idx + 1).padStart(2, '0')}</td>
          <td>
            <div class="worker-name-cell">
              <div class="worker-avatar">${initials}</div>
              <div><div class="wname">${escapeHtml(w.name)}</div><div class="wmobile">${escapeHtml(w.job_title || w.work_type || '')}</div></div>
            </div>
          </td>
          <td>${escapeHtml(w.primary_category || w.work_type || 'General')}</td>
          <td>${escapeHtml(w.experience || '—')}</td>
          <td><span class="job-pill" style="font-size:0.68rem">📅 ${escapeHtml(w.work_date || '')}</span></td>
          <td><span class="dist-badge">${distBadge}</span></td>
          <td style="color:var(--accent2);font-weight:600">${escapeHtml(w.mobile)}</td>
          <td style="font-family:'Syne',sans-serif;font-weight:700;color:var(--accent)">${w.wage ? escapeHtml(w.wage) : '—'}</td>
          <td>
            <div style="display:flex;gap:6px;align-items:center">
              <span class="status-pill status-live" style="font-size:0.7rem;padding:4px 10px">✓ Accepted</span>
              <button class="btn-secondary" style="padding:4px 8px;font-size:0.74rem" onclick="openPrivateChat('worker','${escapeHtml(w.worker_id)}','${escapeHtml(w.name)}','${escapeHtml(w.job_id || '')}','${escapeHtml(w.job_title || '')}')">💬</button>
            </div>
          </td>
        </tr>
      `;
    }).join('');
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="9" style="text-align:center;padding:30px;color:var(--danger)">Unable to load live work roster.</td></tr>`;
  }
}

async function broadcastSmsToWorkers() {
  try {
    const company = currentAdminSession?.company || 'Employer';
    const res = await window.api.broadcastWorkers(
      `Shift Alert from ${company}`,
      'Confirmed shift starts soon. Please arrive on site 15 minutes early with safety gear.'
    );
    showToast(`📱 ${res.message || 'Shift alert processed'}`);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not send broadcast'}`);
  }
}

function printDispatchRoster() {
  window.print();
}

function copyRosterToClipboard() {
  const source = cachedLiveRoster.length ? cachedLiveRoster : cachedWorkers;
  if (!source.length) {
    showToast('⚠️ No workers on roster to copy');
    return;
  }
  const text = source.map(w => `${w.name}: ${w.mobile} (${w.job_title || w.primary_category || ''})`).join('\n');
  if (!navigator.clipboard || typeof navigator.clipboard.writeText !== 'function') {
    showToast('⚠️ Clipboard unavailable — use Print / Save Dispatch PDF instead');
    return;
  }
  navigator.clipboard.writeText(text).then(() => {
    showToast("📋 Worker roster copied to clipboard!");
  }).catch(() => {
    showToast('⚠️ Could not copy to clipboard');
  });
}

function loadAdminSettings() {
  if (currentAdminSession) {
    const fn = document.getElementById('settingsFullName');
    const mob = document.getElementById('settingsMobile');
    const comp = document.getElementById('settingsCompany');
    const gst = document.getElementById('settingsGst');
    const smsCb = document.getElementById('settingsSmsConsent');
    const waCb = document.getElementById('settingsWhatsappConsent');
    if (fn) fn.value = currentAdminSession.name || '';
    if (mob) mob.value = currentAdminSession.mobile ? `+91 ${currentAdminSession.mobile}` : '';
    if (comp) comp.value = currentAdminSession.company || '';
    if (gst) gst.value = currentAdminSession.gst || '';
    if (smsCb) smsCb.checked = Boolean(currentAdminSession.sms_notifications_consent);
    if (waCb) waCb.checked = Boolean(currentAdminSession.whatsapp_notifications_consent);
  }
  loadEmployerVerifications();
}

async function saveAdminSettings() {
  const name = document.getElementById('settingsFullName')?.value.trim();
  const mobile = (currentAdminSession?.mobile || document.getElementById('settingsMobile')?.value || '').replace('+91', '').replace(/\s+/g, '').trim();
  const company = document.getElementById('settingsCompany')?.value.trim();
  const gst = document.getElementById('settingsGst')?.value.trim();
  const sms_notifications_consent = Boolean(document.getElementById('settingsSmsConsent')?.checked);
  const whatsapp_notifications_consent = Boolean(document.getElementById('settingsWhatsappConsent')?.checked);

  if (!mobile || !name) {
    showToast("⚠️ Name and mobile number are required");
    return;
  }

  try {
    const res = await window.api.updateAdminProfile({
      mobile, name, company, gst, sms_notifications_consent, whatsapp_notifications_consent
    });
    currentAdminSession = res.admin;
    localStorage.setItem('dailywork_admin_user', JSON.stringify(currentAdminSession));
    const adminNameEl = document.getElementById('adminNameDisplay');
    const adminAvatarEl = document.getElementById('adminAvatarDisplay');
    const adminGreetEl = document.getElementById('adminGreetingName');
    if (adminNameEl) adminNameEl.textContent = currentAdminSession.name || 'Employer';
    if (adminAvatarEl && currentAdminSession.name) adminAvatarEl.textContent = currentAdminSession.name.substring(0, 2).toUpperCase();
    if (adminGreetEl) adminGreetEl.textContent = currentAdminSession.name ? `, ${currentAdminSession.name}` : '';
    showToast("✅ Contractor profile saved to database!");
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Failed to save settings'}`);
  }
}

let adminCountdownTimer = null;

// Countdown Timer in Admin (powered by real seconds_to_next_job from DB)
function startAdminCountdown(initialSeconds = 0) {
  if (adminCountdownTimer) {
    clearInterval(adminCountdownTimer);
    adminCountdownTimer = null;
  }
  let total = Math.max(0, Number(initialSeconds) || 0);
  const renderTime = () => {
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    const hEl = document.getElementById('ct-h');
    const mEl = document.getElementById('ct-m');
    const sEl = document.getElementById('ct-s');
    if (hEl) hEl.textContent = String(h).padStart(2, '0');
    if (mEl) mEl.textContent = String(m).padStart(2, '0');
    if (sEl) sEl.textContent = String(s).padStart(2, '0');
  };
  renderTime();
  if (total <= 0) return;

  adminCountdownTimer = setInterval(() => {
    if (total <= 0) {
      clearInterval(adminCountdownTimer);
      adminCountdownTimer = null;
      return;
    }
    total--;
    renderTime();
  }, 1000);
}

let currentNotifUnreadOnly = false;

async function refreshUnreadNotificationBadge() {
  try {
    const summary = await window.api.getNotificationSummary(false, 1);
    const navNotifEl = document.getElementById('navNotifCount');
    if (navNotifEl) {
      const unread = Number(summary.unread_count || 0);
      navNotifEl.textContent = unread;
      navNotifEl.classList.toggle('active', unread > 0);
    }
  } catch {
    // Ignore when unauthenticated
  }
}

async function handleNotifBellClick() {
  const modal = document.getElementById('notificationsModal');
  if (modal) {
    modal.classList.add('show');
    await loadNotificationHistory(currentNotifUnreadOnly);
  }
}

function closeNotificationsModal() {
  document.getElementById('notificationsModal')?.classList.remove('show');
}

async function loadNotificationHistory(unreadOnly = false) {
  currentNotifUnreadOnly = Boolean(unreadOnly);
  const tabAll = document.getElementById('notifTabAll');
  const tabUnread = document.getElementById('notifTabUnread');
  if (tabAll && tabUnread) {
    tabAll.style.borderColor = !unreadOnly ? 'var(--accent)' : 'var(--border)';
    tabAll.style.color = !unreadOnly ? 'var(--accent)' : 'var(--muted)';
    tabUnread.style.borderColor = unreadOnly ? 'var(--accent)' : 'var(--border)';
    tabUnread.style.color = unreadOnly ? 'var(--accent)' : 'var(--muted)';
  }

  const listEl = document.getElementById('notificationHistoryList');
  if (!listEl) return;
  listEl.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">Loading notifications...</div>`;

  try {
    const summary = await window.api.getNotificationSummary(unreadOnly, 50);
    const navNotifEl = document.getElementById('navNotifCount');
    if (navNotifEl) {
      const unread = Number(summary.unread_count || 0);
      navNotifEl.textContent = unread;
      navNotifEl.classList.toggle('active', unread > 0);
    }

    const items = summary.notifications || [];
    if (!items.length) {
      listEl.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">${unreadOnly ? 'No unread notifications.' : 'No notification history yet.'}</div>`;
      return;
    }

    listEl.innerHTML = items.map(n => {
      const isUnread = !n.is_read;
      const nid = Number(n.id);
      const canRetry = n.delivery_status === 'failed' && (n.delivery_channel === 'sms' || n.delivery_channel === 'whatsapp');
      return `
      <div style="background:var(--surface);border:1px solid ${isUnread ? 'var(--accent)' : 'var(--border)'};border-radius:12px;padding:12px 14px;display:flex;justify-content:space-between;gap:12px;align-items:flex-start">
        <div style="flex:1">
          <div style="font-weight:700;font-size:0.9rem;color:${isUnread ? 'var(--accent)' : 'var(--text)'}">
            ${isUnread ? '● ' : ''}${escapeHtml(n.title)}
          </div>
          <div style="font-size:0.82rem;color:var(--muted);margin-top:3px">${escapeHtml(n.message)}</div>
          <div style="font-size:0.72rem;color:var(--muted);margin-top:5px">
            ${escapeHtml(n.created_at || '')} · ${escapeHtml(n.notif_type || 'system')}
          </div>
        </div>
        <div style="display:flex;flex-direction:column;gap:6px;flex-shrink:0">
          ${isUnread ? `<button type="button" class="btn-secondary" style="padding:4px 10px;font-size:0.72rem" onclick="markSingleNotifRead(${nid})">Mark Read</button>` : `<span style="font-size:0.72rem;color:var(--muted)">Read</span>`}
          ${canRetry ? `<button type="button" class="btn-secondary" style="padding:4px 10px;font-size:0.72rem;color:var(--accent3)" onclick="retryNotifDelivery(${nid})">Retry</button>` : ''}
        </div>
      </div>`;
    }).join('');
  } catch (err) {
    listEl.innerHTML = `<div style="text-align:center;padding:24px;color:var(--danger)">Unable to load notification history.</div>`;
  }
}

async function markSingleNotifRead(notifId) {
  try {
    await window.api.markNotificationRead(notifId);
    await loadNotificationHistory(currentNotifUnreadOnly);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not mark read'}`);
  }
}

async function markAllVisibleNotificationsRead() {
  try {
    const role = currentRole === 'worker' ? 'worker' : 'admin';
    await window.api.markAllNotificationsRead(role);
    await loadNotificationHistory(currentNotifUnreadOnly);
    showToast('✓ All notifications marked as read');
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update notifications'}`);
  }
}

async function retryNotifDelivery(notifId) {
  try {
    const res = await window.api.retryNotification(notifId);
    showToast(res.success ? '✓ Delivery retried successfully' : `⚠️ Retry attempted: ${res.dispatch?.error || 'pending'}`);
    await loadNotificationHistory(currentNotifUnreadOnly);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Retry failed'}`);
  }
}

// --- LIVE SYNC & REAL-TIME SSE NOTIFICATION HUB ---
function setupLiveSyncListeners() {
  window.api.on('connection', ({ mode }) => {
    const badge = document.getElementById('liveConnStatusBadge');
    if (!badge) return;
    if (mode === 'sse') {
      badge.textContent = '🟢 Live SSE Stream';
      badge.style.color = 'var(--accent2)';
    } else if (mode === 'reconnecting') {
      badge.textContent = '🟡 Reconnecting (Polling Backup)';
      badge.style.color = 'var(--accent3)';
    } else if (mode === 'polling') {
      badge.textContent = '🔄 Live Polling Fallback';
      badge.style.color = 'var(--blue)';
    } else {
      badge.textContent = '⚪ Offline';
      badge.style.color = 'var(--muted)';
    }
  });

  window.api.on('worker_registered', () => {
    if (currentRole === 'admin') {
      loadAdminDashboard();
      loadAdminRegisteredWorkers();
      loadAdminLiveList();
    }
  });

  const refreshEmployerViews = () => {
    if (currentRole === 'admin') {
      loadAdminDashboard();
      loadAdminMyJobs();
      loadEmployerApplications();
      loadAdminRegisteredWorkers();
    }
  };

  window.api.on('worker_applied', refreshEmployerViews);
  window.api.on('application_withdrawn', refreshEmployerViews);
  window.api.on('invitation_accepted', refreshEmployerViews);
  window.api.on('invitation_declined', refreshEmployerViews);
  window.api.on('job_reminder', () => {
    if (currentRole === 'admin') loadAdminDashboard();
    if (currentRole === 'worker') loadWorkerMyWork();
  });

  const refreshWorkerViews = () => {
    if (currentRole === 'worker') {
      loadAvailableJobsForWorker();
      if (currentWorkerTab === 'myWork') loadWorkerMyWork();
    }
  };

  window.api.on('job_posted', refreshWorkerViews);
  window.api.on('job_matched', refreshWorkerViews);
  window.api.on('schedule_changed', refreshWorkerViews);
  window.api.on('job_invitation', () => {
    if (currentRole === 'worker') loadWorkerMyWork();
  });
  window.api.on('application_accepted', refreshWorkerViews);
  window.api.on('application_rejected', refreshWorkerViews);
  window.api.on('application_status', refreshWorkerViews);
  window.api.on('worker_confirmed', refreshWorkerViews);

  window.api.on('attendance_checked_in', () => {
    if (currentRole === 'admin') loadAdminAttendancePage();
  });
  window.api.on('attendance_checked_out', () => {
    if (currentRole === 'admin') loadAdminAttendancePage();
  });
  window.api.on('attendance_approved', () => {
    if (currentRole === 'worker' && currentWorkerTab === 'attendance') loadWorkerAttendancePage();
  });
  window.api.on('attendance_rejected', () => {
    if (currentRole === 'worker' && currentWorkerTab === 'attendance') loadWorkerAttendancePage();
  });

  const refreshStage2WagesViews = () => {
    if (currentRole === 'worker' && currentWorkerTab === 'wages') loadWorkerWagesPage();
    if (currentRole === 'admin' && document.getElementById('admin-page-wages')?.classList.contains('active')) {
      loadAdminWagesPage();
    }
  };
  ['wage_approved', 'payment_pending', 'payment_processing', 'payment_paid', 'payment_failed'].forEach(ev => {
    window.api.on(ev, refreshStage2WagesViews);
  });

  ['review_received', 'review_moderated', 'verification_verified', 'verification_rejected'].forEach(ev => {
    window.api.on(ev, () => {
      if (currentRole === 'worker') {
        loadWorkerVerifications();
        if (currentWorkerTab === 'myWork') loadWorkerMyWork();
      } else if (currentRole === 'admin') {
        loadEmployerVerifications();
        loadEmployerApplications();
      }
    });
  });

  ['complaint_submitted', 'complaint_updated'].forEach(ev => {
    window.api.on(ev, () => {
      if (currentRole === 'worker' && currentWorkerTab === 'complaints') loadUserComplaints('worker');
      if (currentRole === 'admin' && document.getElementById('admin-page-complaints')?.classList.contains('active')) {
        loadUserComplaints('employer');
      }
      if (currentRole === 'platform_admin') loadPlatformAdminOverview();
    });
  });

  window.api.on('account_suspended', (notif) => {
    showToast(`⚠️ ${notif?.message || 'Your account was suspended by Platform Admin.'}`);
    setTimeout(() => logout(), 1200);
  });

  window.api.on('job_moderated', () => {
    if (currentRole === 'admin') {
      loadAdminDashboard();
      loadAdminMyJobs();
    }
    if (currentRole === 'worker') loadAvailableJobsForWorker();
  });

  window.api.on('chat_message', (msg) => {
    handleIncomingChatEvent(msg);
  });
  window.api.on('chat_read', () => {
    if (activeChatPartner && isChatWorkspaceVisible()) {
      loadActiveChatMessages(false);
    }
    refreshChatUnreadBadges();
  });
  window.api.on('chat_poll', () => {
    refreshChatUnreadBadges();
    if (activeChatPartner && isChatWorkspaceVisible()) {
      loadActiveChatMessages(false);
    }
  });

  window.api.on('any', () => {
    refreshUnreadNotificationBadge();
    const modal = document.getElementById('notificationsModal');
    if (modal && modal.classList.contains('show')) {
      loadNotificationHistory(currentNotifUnreadOnly);
    }
  });
}

function showLiveAlert(notif) {
  const toast = document.getElementById('liveNotifToast');
  if (!toast) return;
  document.getElementById('liveNotifTitle').textContent = notif.title;
  document.getElementById('liveNotifDesc').textContent = notif.message;
  toast.classList.add('show');
  setTimeout(() => toast.classList.remove('show'), 5000);
}

// --- MULTILINGUAL CONTROLLER ---
function t(key) {
  return getTranslation(window.currentAppLang, key);
}

function setAppLanguage(lang) {
  window.currentAppLang = lang;
  localStorage.setItem('dailywork_lang', lang);
  document.documentElement.lang = lang;

  const langSelect = document.getElementById('langSelect');
  if (langSelect && langSelect.value !== lang) {
    langSelect.value = lang;
  }

  // Translate all [data-i18n]
  document.querySelectorAll('[data-i18n]').forEach(el => {
    const key = el.getAttribute('data-i18n');
    const val = t(key);
    if (el.querySelector('.required')) {
      el.innerHTML = val + ' <span class="required" style="color:var(--accent)">*</span>';
    } else {
      el.textContent = val;
    }
  });

  // Translate [data-i18n-html]
  document.querySelectorAll('[data-i18n-html]').forEach(el => {
    const key = el.getAttribute('data-i18n-html');
    el.innerHTML = t(key);
  });

  // Translate [data-i18n-ph] (placeholders)
  document.querySelectorAll('[data-i18n-ph]').forEach(el => {
    const key = el.getAttribute('data-i18n-ph');
    el.setAttribute('placeholder', t(key));
  });

  // Update dynamic badges
  if (currentRole === 'worker') {
    document.getElementById('navBadgePortal').textContent = t('nav.worker');
  } else if (currentRole === 'admin') {
    document.getElementById('navBadgePortal').textContent = t('nav.admin');
  }

  showToast(`✓ Language: ${document.getElementById('langSelect')?.selectedOptions[0]?.text || lang.toUpperCase()}`);
}

// Speech Triggers
function speakTextAloud(text) {
  window.speechEngine.speak(text, window.currentAppLang);
}

function speakLabelAloud(btn, targetSelector) {
  window.speechEngine.speakElement(btn, targetSelector, window.currentAppLang);
}

function startVoiceInput(targetInputId, btn) {
  window.speechEngine.listen(targetInputId, btn, window.currentAppLang);
}

// General Toast
function showToast(msg) {
  const tEl = document.getElementById('toast');
  if (!tEl) return;
  tEl.textContent = msg;
  tEl.classList.add('show');
  setTimeout(() => tEl.classList.remove('show'), 3000);
}

// ==================================================
// STAGE 1: PRIVATE CHAT & DIGITAL ATTENDANCE UI
// ==================================================

let activeChatPartner = null; // { roleScope, partnerType, partnerId, partnerName, jobId, jobTitle }
let qrMediaStream = null;
let qrScanTimer = null;

function isChatWorkspaceVisible() {
  if (currentRole === 'worker') return currentWorkerTab === 'messages';
  if (currentRole === 'admin') return document.getElementById('admin-page-messages')?.classList.contains('active');
  return false;
}

async function refreshChatUnreadBadges() {
  if (!currentRole || currentRole === 'platform_admin') return;
  try {
    const res = await window.api.getChatThreads();
    const unread = Number(res.total_unread || 0);
    const wBadge = document.getElementById('workerChatUnreadBadge');
    const eBadge = document.getElementById('employerChatUnreadBadge');
    if (wBadge) {
      wBadge.textContent = unread;
      wBadge.style.display = unread > 0 ? 'inline-flex' : 'none';
    }
    if (eBadge) {
      eBadge.textContent = unread;
      eBadge.style.display = unread > 0 ? 'inline-flex' : 'none';
    }
  } catch {
    // User may still be on onboarding step before worker profile creation
  }
}

function openPrivateChat(partnerType, partnerId, partnerName = '', jobId = '', jobTitle = '') {
  const roleScope = currentRole === 'worker' ? 'worker' : 'employer';
  activeChatPartner = {
    roleScope,
    partnerType,
    partnerId,
    partnerName: partnerName || partnerId,
    jobId: jobId || '',
    jobTitle: jobTitle || ''
  };
  if (currentRole === 'worker') {
    switchWorkerTab('messages');
  } else {
    showAdminPage('messages');
  }
}

async function loadChatWorkspace(roleScope) {
  const threadsEl = document.getElementById(roleScope === 'worker' ? 'workerChatThreadsList' : 'employerChatThreadsList');
  if (!threadsEl) return;

  if (roleScope === 'worker' && (!currentWorkerSession || !currentWorkerSession.id)) {
    threadsEl.innerHTML = `<div style="padding:18px;color:var(--muted);font-size:0.84rem">Complete registration first to chat with employers.</div>`;
    return;
  }

  try {
    const data = await window.api.getChatThreads();
    const threads = data.threads || [];
    refreshChatUnreadBadges();

    if (!threads.length && !activeChatPartner) {
      threadsEl.innerHTML = `<div style="padding:18px;color:var(--muted);font-size:0.84rem">No conversations yet. Apply for a job or click 💬 Chat on a job/worker card.</div>`;
      return;
    }

    threadsEl.innerHTML = threads.map(th => {
      const isAct = activeChatPartner && activeChatPartner.partnerType === th.partner_type && activeChatPartner.partnerId === th.partner_id;
      const unreadPill = th.unread_count > 0 ? `<span class="tab-unread-pill">${Number(th.unread_count)}</span>` : '';
      return `
        <button type="button" class="chat-thread-item ${isAct ? 'active' : ''}"
          onclick="selectChatThread('${roleScope}','${escapeHtml(th.partner_type)}','${escapeHtml(th.partner_id)}','${escapeHtml(th.partner_name)}','${escapeHtml(th.job_id || '')}','${escapeHtml(th.job_title || th.partner_subtitle || '')}')">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:6px">
            <strong style="font-size:0.88rem">${escapeHtml(th.partner_name)}</strong>
            ${unreadPill}
          </div>
          <div style="font-size:0.74rem;color:var(--muted);margin-top:2px">${escapeHtml(th.job_title || th.partner_subtitle || '')}</div>
          ${th.last_message ? `<div style="font-size:0.76rem;color:var(--text);opacity:0.82;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeHtml(th.last_message)}</div>` : ''}
        </button>
      `;
    }).join('');

    if (!activeChatPartner && threads.length > 0) {
      const first = threads[0];
      activeChatPartner = {
        roleScope,
        partnerType: first.partner_type,
        partnerId: first.partner_id,
        partnerName: first.partner_name,
        jobId: first.job_id || '',
        jobTitle: first.job_title || first.partner_subtitle || ''
      };
    }

    if (activeChatPartner) {
      await loadActiveChatMessages(true);
    }
  } catch (err) {
    threadsEl.innerHTML = `<div style="padding:18px;color:var(--danger);font-size:0.84rem">${escapeHtml(err.message || 'Could not load conversations.')}</div>`;
  }
}

async function selectChatThread(roleScope, partnerType, partnerId, partnerName, jobId = '', jobTitle = '') {
  activeChatPartner = { roleScope, partnerType, partnerId, partnerName, jobId, jobTitle };
  await loadChatWorkspace(roleScope);
}

async function refreshActiveChat() {
  if (!activeChatPartner) return;
  await loadActiveChatMessages(true);
}

async function loadActiveChatMessages(markRead = true) {
  if (!activeChatPartner) return;
  const scope = activeChatPartner.roleScope || (currentRole === 'worker' ? 'worker' : 'employer');
  const titleEl = document.getElementById(scope === 'worker' ? 'workerChatPartnerTitle' : 'employerChatPartnerTitle');
  const subEl = document.getElementById(scope === 'worker' ? 'workerChatPartnerSub' : 'employerChatPartnerSub');
  const streamEl = document.getElementById(scope === 'worker' ? 'workerChatStreamBox' : 'employerChatStreamBox');
  if (!streamEl) return;

  if (titleEl) titleEl.textContent = activeChatPartner.partnerName || 'Conversation';
  if (subEl) subEl.textContent = activeChatPartner.jobTitle ? `Job: ${activeChatPartner.jobTitle}` : `${activeChatPartner.partnerType} (${activeChatPartner.partnerId})`;

  const myType = currentRole === 'worker' ? 'worker' : 'employer';
  const myId = currentRole === 'worker' ? currentWorkerSession?.id : currentAdminSession?.id;

  try {
    const res = await window.api.getChatThread(activeChatPartner.partnerType, activeChatPartner.partnerId, activeChatPartner.jobId);
    const msgs = res.messages || [];

    if (!msgs.length) {
      streamEl.innerHTML = `<div style="text-align:center;color:var(--muted);margin:auto">No messages yet. Say hello to start coordinating.</div>`;
    } else {
      streamEl.innerHTML = msgs.map(m => {
        const isMine = (m.sender_type === myType && String(m.sender_id) === String(myId));
        const ts = escapeHtml((m.created_at || '').replace('T', ' ').slice(0, 16));
        const readTag = isMine ? (m.is_read ? '✓✓ Read' : '✓ Sent') : '';
        return `
          <div class="chat-bubble ${isMine ? 'mine' : 'theirs'}">
            <div>${escapeHtml(m.body)}</div>
            <div class="chat-meta">
              <span>${ts}</span>
              ${readTag ? `<span style="color:${m.is_read ? 'var(--accent2)' : 'var(--muted)'}">${readTag}</span>` : ''}
            </div>
          </div>
        `;
      }).join('');
      streamEl.scrollTop = streamEl.scrollHeight;
    }

    if (markRead && msgs.some(m => m.receiver_type === myType && !m.is_read)) {
      await window.api.markChatRead(activeChatPartner.partnerType, activeChatPartner.partnerId, activeChatPartner.jobId);
      refreshChatUnreadBadges();
    }
  } catch (err) {
    streamEl.innerHTML = `<div style="text-align:center;color:var(--danger);margin:auto">${escapeHtml(err.message || 'Unable to load chat history.')}</div>`;
  }
}

async function sendChatMessageFromUi(roleScope) {
  const input = document.getElementById(roleScope === 'worker' ? 'workerChatInput' : 'employerChatInput');
  const body = input?.value.trim() || '';
  if (!activeChatPartner) {
    showToast('⚠️ Select a conversation first');
    return;
  }
  if (!body) return;
  try {
    await window.api.sendChatMessage(activeChatPartner.partnerType, activeChatPartner.partnerId, body, activeChatPartner.jobId);
    if (input) input.value = '';
    await loadActiveChatMessages(false);
    await loadChatWorkspace(roleScope);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Message could not be sent'}`);
  }
}

function handleIncomingChatEvent(msg) {
  if (!msg || !msg.id) return;
  refreshChatUnreadBadges();
  if (activeChatPartner && isChatWorkspaceVisible()) {
    const pType = activeChatPartner.partnerType;
    const pId = activeChatPartner.partnerId;
    if ((msg.sender_type === pType && msg.sender_id === pId) || (msg.receiver_type === pType && msg.receiver_id === pId)) {
      loadActiveChatMessages(true);
      return;
    }
  }
  const myType = currentRole === 'worker' ? 'worker' : 'employer';
  if (msg.receiver_type === myType) {
    showToast(`💬 New message from ${msg.sender_name || msg.sender_type}: ${(msg.body || '').slice(0, 40)}`);
  }
}

// --- DIGITAL ATTENDANCE UI ---
function openWorkerAttendanceForJob(jobId) {
  switchWorkerTab('attendance');
  setTimeout(() => {
    const sel = document.getElementById('workerAttJobSelect');
    if (sel && jobId) {
      sel.value = jobId;
      loadWorkerAttendancePage();
    }
  }, 150);
}

async function loadWorkerAttendancePage() {
  const sel = document.getElementById('workerAttJobSelect');
  const dateInp = document.getElementById('workerAttDateInput');
  const histEl = document.getElementById('workerAttendanceHistoryList');
  if (!histEl) return;

  if (dateInp && !dateInp.value) {
    dateInp.value = new Date().toISOString().slice(0, 10);
  }

  if (!currentWorkerSession || !currentWorkerSession.id) {
    histEl.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">Complete your worker registration first to check in for accepted jobs.</div>`;
    return;
  }

  try {
    const [histData, attRows] = await Promise.all([
      window.api.getWorkerHistory(currentWorkerSession.id),
      window.api.getAttendance({ worker_id: currentWorkerSession.id })
    ]);

    if (sel) {
      const prev = sel.value;
      const accepted = histData.accepted_jobs || [];
      sel.innerHTML = `<option value="">Select an accepted job</option>` + accepted.map(j =>
        `<option value="${escapeHtml(j.job_id)}">${escapeHtml(j.job_title)} (${escapeHtml(j.work_date || 'Scheduled')})</option>`
      ).join('');
      if (prev) sel.value = prev;
      else if (accepted.length === 1) sel.value = accepted[0].job_id;
    }

    if (!attRows.length) {
      histEl.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">No attendance check-ins recorded yet.</div>`;
      return;
    }

    histEl.innerHTML = attRows.map(a => {
      const ap = a.approval_status || 'Pending';
      const apClass = ap === 'Approved' ? 'att-badge-ok' : (ap === 'Rejected' ? 'att-badge-bad' : 'att-badge-warn');
      const gpsTag = a.check_in_location_verified
        ? `<span class="att-badge-ok">📍 GPS Verified (${a.check_in_distance_km ?? 0} km)</span>`
        : (a.check_in_distance_km !== null && a.check_in_distance_km !== undefined ? `<span class="att-badge-warn">📍 ${a.check_in_distance_km} km from site</span>` : '');
      return `
        <div class="job-item-card">
          <div>
            <div class="job-headline">${escapeHtml(a.job_title || a.job_id)} <span class="${apClass}">${escapeHtml(ap)}</span></div>
            <div class="job-subline">📅 ${escapeHtml(a.work_date)} · Method: <strong>${escapeHtml((a.check_in_method || 'manual').toUpperCase())}</strong> · Status: ${escapeHtml(a.status || 'Checked In')}</div>
            <div class="job-subline">🕒 In: ${escapeHtml(a.check_in_at || '—')} · Out: ${escapeHtml(a.check_out_at || '—')} ${a.hours_worked ? `· ⏱ ${Number(a.hours_worked)} hrs` : ''}</div>
            <div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap">${gpsTag}</div>
          </div>
        </div>
      `;
    }).join('');
  } catch (err) {
    histEl.innerHTML = `<div style="text-align:center;padding:24px;color:var(--danger)">Unable to load attendance history.</div>`;
  }
}

function _captureOptionalGpsCoords() {
  return new Promise((resolve) => {
    const useGps = document.getElementById('workerAttVerifyGps')?.checked;
    const statusEl = document.getElementById('workerAttGpsStatus');
    if (!useGps) {
      resolve(null);
      return;
    }
    if (!navigator.geolocation) {
      if (statusEl) statusEl.textContent = 'Browser geolocation unavailable — proceeding without GPS.';
      resolve(null);
      return;
    }
    if (statusEl) statusEl.textContent = 'Capturing GPS coordinates for site verification...';
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        const coords = {
          latitude: Number(pos.coords.latitude.toFixed(6)),
          longitude: Number(pos.coords.longitude.toFixed(6))
        };
        if (statusEl) statusEl.textContent = `✓ GPS attached (~${Math.round(pos.coords.accuracy || 0)}m)`;
        resolve(coords);
      },
      () => {
        if (statusEl) statusEl.textContent = 'GPS permission skipped — checking in without coordinates.';
        resolve(null);
      },
      { enableHighAccuracy: false, timeout: 6000, maximumAge: 60000 }
    );
  });
}

async function submitWorkerCheckIn(useQr = false) {
  const jobId = document.getElementById('workerAttJobSelect')?.value || '';
  const workDate = document.getElementById('workerAttDateInput')?.value || '';
  const qrToken = document.getElementById('workerAttQrToken')?.value.trim() || '';
  if (!jobId) {
    showToast('⚠️ Select an accepted job first');
    return;
  }
  if (useQr && !qrToken) {
    showToast('⚠️ Scan or enter the employer QR token first');
    return;
  }
  try {
    const gps = await _captureOptionalGpsCoords();
    const payload = {
      job_id: jobId,
      work_date: workDate || undefined,
      method: (useQr || qrToken) ? 'qr' : 'worker_self',
      qr_token: qrToken || undefined,
      ...(gps || {})
    };
    const res = await window.api.workerCheckIn(payload);
    showToast(`✓ Checked in (${res.attendance?.check_in_method?.toUpperCase() || 'OK'})!`);
    stopWorkerQrScan();
    loadWorkerAttendancePage();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Check-in failed'}`);
  }
}

async function submitWorkerCheckOut() {
  const jobId = document.getElementById('workerAttJobSelect')?.value || '';
  const workDate = document.getElementById('workerAttDateInput')?.value || '';
  const qrToken = document.getElementById('workerAttQrToken')?.value.trim() || '';
  if (!jobId) {
    showToast('⚠️ Select your job first');
    return;
  }
  try {
    const gps = await _captureOptionalGpsCoords();
    const res = await window.api.workerCheckOut({
      job_id: jobId,
      work_date: workDate || undefined,
      qr_token: qrToken || undefined,
      ...(gps || {})
    });
    showToast(`✓ Checked out! Hours worked: ${res.attendance?.hours_worked ?? 0} hrs`);
    loadWorkerAttendancePage();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Check-out failed'}`);
  }
}

async function startWorkerQrScan() {
  const wrap = document.getElementById('workerQrCameraWrap');
  const video = document.getElementById('workerQrVideo');
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    showToast('ℹ️ Camera not available — enter the LL-XXXX QR code printed at site.');
    return;
  }
  try {
    qrMediaStream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' } });
    if (video) video.srcObject = qrMediaStream;
    if (wrap) wrap.style.display = 'block';

    if (typeof window.BarcodeDetector === 'function') {
      const detector = new window.BarcodeDetector({ formats: ['qr_code'] });
      if (qrScanTimer) clearInterval(qrScanTimer);
      qrScanTimer = setInterval(async () => {
        if (!video || video.readyState < 2) return;
        try {
          const codes = await detector.detect(video);
          if (codes && codes.length && codes[0].rawValue) {
            const val = String(codes[0].rawValue).trim();
            const inp = document.getElementById('workerAttQrToken');
            if (inp) inp.value = val;
            showToast('📷 Site QR scanned! Click QR Check In to submit.');
            stopWorkerQrScan();
          }
        } catch {}
      }, 450);
    } else {
      showToast('ℹ️ Camera opened. Enter the LL-XXXX code shown below the employer QR.');
    }
  } catch {
    showToast('ℹ️ Camera permission denied — enter the site QR code manually.');
  }
}

function stopWorkerQrScan() {
  if (qrScanTimer) {
    clearInterval(qrScanTimer);
    qrScanTimer = null;
  }
  if (qrMediaStream) {
    qrMediaStream.getTracks().forEach(t => t.stop());
    qrMediaStream = null;
  }
  const wrap = document.getElementById('workerQrCameraWrap');
  if (wrap) wrap.style.display = 'none';
}

async function loadAdminAttendancePage() {
  const jobSel = document.getElementById('adminAttJobSelect');
  const dateInp = document.getElementById('adminAttDateInput');
  const tbody = document.getElementById('adminAttendanceTableBody');
  if (!tbody) return;

  if (dateInp && !dateInp.value) {
    dateInp.value = new Date().toISOString().slice(0, 10);
  }

  try {
    const myJobs = await window.api.getJobs({ mine: true });
    if (jobSel) {
      const prev = jobSel.value;
      jobSel.innerHTML = `<option value="">All My Jobs</option>` + myJobs.map(j =>
        `<option value="${escapeHtml(j.id)}">${escapeHtml(j.job_title || j.work_type)} (${escapeHtml(j.work_date || '')})</option>`
      ).join('');
      if (prev) jobSel.value = prev;
    }

    const filterJobId = jobSel?.value || '';
    const rows = await window.api.getAttendance(filterJobId ? { job_id: filterJobId } : {});
    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;padding:36px;color:var(--muted)">No attendance records yet for your jobs. Generate a Site QR Code or approve worker check-ins here.</td></tr>`;
      return;
    }

    tbody.innerHTML = rows.map(a => {
      const ap = a.approval_status || 'Pending';
      const apClass = ap === 'Approved' ? 'att-badge-ok' : (ap === 'Rejected' ? 'att-badge-bad' : 'att-badge-warn');
      const gpsBadge = a.check_in_location_verified
        ? `<span class="att-badge-ok">GPS OK (${a.check_in_distance_km ?? 0} km)</span>`
        : (a.check_in_distance_km !== null && a.check_in_distance_km !== undefined
            ? `<span class="att-badge-warn">${a.check_in_distance_km} km away</span>`
            : `<span style="color:var(--muted);font-size:0.75rem">${escapeHtml((a.check_in_method || 'manual').toUpperCase())}</span>`);
      return `
        <tr>
          <td>
            <div style="font-weight:700">${escapeHtml(a.worker_name || a.worker_id)}</div>
            <div style="font-size:0.74rem;color:var(--muted)">${escapeHtml(a.worker_trade || '')}</div>
          </td>
          <td>
            <div>${escapeHtml(a.job_title || a.job_id)}</div>
            <div style="font-size:0.74rem;color:var(--muted)">📅 ${escapeHtml(a.work_date)}</div>
          </td>
          <td>
            <div style="font-size:0.8rem">${escapeHtml(a.check_in_at || '—')}</div>
            <div style="font-size:0.72rem;color:var(--muted)">${escapeHtml((a.check_in_method || 'manual').toUpperCase())}</div>
          </td>
          <td>
            <div style="font-size:0.8rem">${escapeHtml(a.check_out_at || '—')}</div>
            <div style="font-size:0.72rem;color:var(--accent)">${a.hours_worked ? `${Number(a.hours_worked)} hrs` : 'In Progress'}</div>
          </td>
          <td>${gpsBadge}</td>
          <td><span class="${apClass}">${escapeHtml(ap)}</span></td>
          <td>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              ${ap !== 'Approved' ? `<button class="confirm-btn" onclick="decideAdminAttendance(${Number(a.id)}, 'Approved')">✓ Approve</button>` : ''}
              ${ap !== 'Rejected' ? `<button class="btn-secondary" style="padding:5px 10px;font-size:0.74rem;color:var(--danger)" onclick="decideAdminAttendance(${Number(a.id)}, 'Rejected')">Reject</button>` : ''}
            </div>
          </td>
        </tr>
      `;
    }).join('');
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;padding:30px;color:var(--danger)">Unable to load attendance logs.</td></tr>`;
  }
}

async function generateAdminJobQr() {
  const jobId = document.getElementById('adminAttJobSelect')?.value || '';
  const workDate = document.getElementById('adminAttDateInput')?.value || '';
  if (!jobId) {
    showToast('⚠️ Select a specific job site first to generate its QR code');
    return;
  }
  try {
    const res = await window.api.generateAttendanceQr(jobId, workDate);
    const qr = res.qr;
    const box = document.getElementById('adminQrOutputBox');
    const svgWrap = document.getElementById('adminQrSvgWrap');
    const codeEl = document.getElementById('adminQrShortCode');
    const metaEl = document.getElementById('adminQrMeta');
    if (svgWrap) svgWrap.innerHTML = qr.qr_svg;
    if (codeEl) codeEl.textContent = qr.short_code;
    if (metaEl) metaEl.textContent = `Job: ${qr.job_title} · Date: ${qr.work_date} · Expires (UTC): ${qr.expires_at}`;
    if (box) box.style.display = 'block';
    showToast('✓ Site Attendance QR Code generated!');
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not generate QR code'}`);
  }
}

async function decideAdminAttendance(attId, decision) {
  try {
    await window.api.decideAttendance(attId, decision);
    showToast(`✓ Attendance marked ${decision}`);
    loadAdminAttendancePage();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not update attendance'}`);
  }
}

// --- STAGE 2: WAGE MANAGEMENT & RAZORPAY PAYMENT GATEWAY UI ---

function _payBadgeClass(status) {
  const s = String(status || 'Pending');
  if (s === 'Paid' || s === 'Completed' || s === 'Approved') return 'att-badge-ok';
  if (s === 'Failed' || s === 'Rejected') return 'att-badge-bad';
  return 'att-badge-warn';
}

function _fmtInr(val) {
  const num = Number(val || 0);
  return Number.isInteger(num) ? `₹${num}` : `₹${num.toFixed(2)}`;
}

async function loadWorkerWagesPage() {
  const wageList = document.getElementById('workerWageHistoryList');
  const payList = document.getElementById('workerPaymentHistoryList');
  if (!wageList || !payList) return;

  if (!currentWorkerSession || !currentWorkerSession.id || String(currentWorkerSession.id).startsWith('PENDING-')) {
    wageList.innerHTML = `<div style="text-align:center;padding:30px;color:var(--muted)">Complete your worker registration first to track wages &amp; payments.</div>`;
    payList.innerHTML = '';
    return;
  }

  try {
    const [summary, wages, payments] = await Promise.all([
      window.api.getWageSummary(),
      window.api.getWages(),
      window.api.getPayments()
    ]);

    const setEl = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.textContent = v;
    };
    setEl('wWageTotalPayable', _fmtInr(summary.total_payable || 0));
    setEl('wWagePaidAmount', _fmtInr(summary.paid_amount || 0));
    setEl('wWagePendingAmount', _fmtInr(summary.pending_amount || 0));
    setEl('wWageApprovedDays', String(summary.approved_work_days || 0));

    if (!wages.length) {
      wageList.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">No wage records recorded yet for your shifts.</div>`;
    } else {
      wageList.innerHTML = wages.map(w => {
        const paySt = w.status === 'Paid' ? 'Paid' : (w.payment_status || 'Pending');
        const apSt = w.approval_status || 'Pending';
        const extras = [];
        if (Number(w.bonus_amount || 0) > 0) extras.push(`+${_fmtInr(w.bonus_amount)} bonus`);
        if (Number(w.deduction_amount || 0) > 0) extras.push(`-${_fmtInr(w.deduction_amount)} deduction`);
        return `
          <div class="job-card">
            <div>
              <div style="font-family:'Syne',sans-serif;font-weight:700;font-size:0.98rem">${escapeHtml(w.job_title || w.job_id)}</div>
              <div style="font-size:0.8rem;color:var(--muted);margin-top:3px">
                Employer: ${escapeHtml(w.employer_name || 'Verified Employer')} · Date: ${escapeHtml(w.work_date)}
              </div>
              <div style="font-size:0.82rem;margin-top:5px">
                ${_fmtInr(w.daily_wage)}/day × ${Number(w.days_worked || 1)} day(s)
                ${extras.length ? ` (${escapeHtml(extras.join(', '))})` : ''}
                = <strong style="color:var(--accent)">${_fmtInr(w.net_amount)}</strong>
              </div>
              ${w.notes ? `<div style="font-size:0.74rem;color:var(--muted);margin-top:4px">${escapeHtml(w.notes)}</div>` : ''}
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
              <span class="${_payBadgeClass(apSt)}">${w.work_completed ? 'Work Completed · ' : ''}${escapeHtml(apSt)}</span>
              <span class="${_payBadgeClass(paySt)}">Payment: ${escapeHtml(paySt)}</span>
            </div>
          </div>
        `;
      }).join('');
    }

    if (!payments.length) {
      payList.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">No payment transactions initiated yet.</div>`;
    } else {
      payList.innerHTML = payments.map(p => {
        const st = p.status || 'Pending';
        const dateVal = p.paid_at || p.updated_at || p.created_at || '';
        return `
          <div class="job-card">
            <div>
              <div style="font-family:'Syne',sans-serif;font-weight:700;font-size:0.96rem">
                ${_fmtInr(p.amount)} · ${escapeHtml(p.job_title || p.job_id || 'Wage Payout')}
              </div>
              <div style="font-size:0.78rem;color:var(--muted);margin-top:3px">
                Ref: <strong>${escapeHtml(p.transaction_ref || ('PAY-' + p.id))}</strong> · ${escapeHtml(p.payment_method || 'Razorpay')}
                ${dateVal ? ` · ${escapeHtml(dateVal)}` : ''}
              </div>
              ${p.failure_reason ? `<div style="font-size:0.74rem;color:var(--danger);margin-top:4px">${escapeHtml(p.failure_reason)}</div>` : ''}
            </div>
            <div>
              <span class="${_payBadgeClass(st)}">${escapeHtml(st)}</span>
            </div>
          </div>
        `;
      }).join('');
    }
  } catch (err) {
    wageList.innerHTML = `<div style="text-align:center;padding:28px;color:var(--danger)">Unable to load wage &amp; payment history.</div>`;
  }
}

let cachedEmployerWageJobs = [];
let cachedEmployerWageWorkers = [];

async function loadAdminWagesPage() {
  const wagesTbody = document.getElementById('adminWagesTableBody');
  const payTbody = document.getElementById('adminPaymentsTableBody');
  if (!wagesTbody || !payTbody) return;

  const dateInp = document.getElementById('adminWageDateInput');
  if (dateInp && !dateInp.value) {
    dateInp.value = new Date().toISOString().slice(0, 10);
  }

  try {
    const [gwCfg, myJobs, summary, wages, payments] = await Promise.all([
      window.api.getPaymentConfig(),
      window.api.getJobs({ mine: true }),
      window.api.getWageSummary(),
      window.api.getWages(),
      window.api.getPayments()
    ]);

    cachedEmployerWageJobs = Array.isArray(myJobs) ? myJobs : [];
    const gwPill = document.getElementById('adminPayGatewayStatus');
    if (gwPill) {
      if (gwCfg.configured && gwCfg.mode === 'sandbox') {
        gwPill.className = 'status-pill status-live';
        gwPill.textContent = 'Razorpay Sandbox Active';
      } else if (gwCfg.configured && gwCfg.mode === 'live') {
        gwPill.className = 'status-pill status-live';
        gwPill.textContent = 'Razorpay Live Active';
      } else if (gwCfg.mode === 'live_blocked') {
        gwPill.className = 'status-pill status-open';
        gwPill.textContent = 'Live Keys Blocked (Sandbox Mode)';
      } else {
        gwPill.className = 'status-pill status-open';
        gwPill.textContent = 'Gateway Keys Not Configured';
      }
    }

    const setEl = (id, v) => {
      const el = document.getElementById(id);
      if (el) el.textContent = v;
    };
    setEl('eWageTotalPayable', _fmtInr(summary.total_payable || 0));
    setEl('eWagePaidAmount', _fmtInr(summary.paid_amount || 0));
    setEl('eWagePendingAmount', _fmtInr(summary.pending_amount || 0));
    setEl('eWageRecordCount', String(summary.total_wage_records || 0));

    const jobSel = document.getElementById('adminWageJobSelect');
    if (jobSel) {
      const prevJob = jobSel.value;
      jobSel.innerHTML = `<option value="">Select Job Posting</option>` + cachedEmployerWageJobs.map(j =>
        `<option value="${escapeHtml(j.id)}">${escapeHtml(j.job_title || j.work_type)} (${escapeHtml(j.work_date || '')} · ₹${escapeHtml(String(j.daily_wage || ''))}/day)</option>`
      ).join('');
      if (prevJob) jobSel.value = prevJob;
      if (jobSel.value) await onAdminWageJobChange();
    }

    if (!wages.length) {
      wagesTbody.innerHTML = `<tr><td colspan="7" style="text-align:center;padding:34px;color:var(--muted)">No wage records yet. Select a job &amp; worker above or calculate from approved attendance.</td></tr>`;
    } else {
      wagesTbody.innerHTML = wages.map(w => {
        const paySt = w.status === 'Paid' ? 'Paid' : (w.payment_status || 'Pending');
        const apSt = w.approval_status || 'Pending';
        const canApprove = apSt !== 'Approved';
        const canPay = w.status !== 'Paid' && !['Pending', 'Processing', 'Paid', 'Completed'].includes(w.payment_status || '');
        const payActionLabel = (w.payment_status === 'Failed') ? '↻ Retry Payment' : '💳 Pay Now';
        return `
          <tr>
            <td>
              <div style="font-weight:700">${escapeHtml(w.worker_name || w.worker_id)}</div>
              <div style="font-size:0.74rem;color:var(--muted)">${escapeHtml(w.worker_trade || w.worker_id)}</div>
            </td>
            <td>
              <div>${escapeHtml(w.job_title || w.job_id)}</div>
              <div style="font-size:0.74rem;color:var(--muted)">📅 ${escapeHtml(w.work_date)}</div>
            </td>
            <td>
              <div>${_fmtInr(w.daily_wage)} × ${Number(w.days_worked || 1)}d</div>
              <div style="font-size:0.72rem;color:var(--muted)">+${_fmtInr(w.bonus_amount)} / -${_fmtInr(w.deduction_amount)}</div>
            </td>
            <td><strong style="color:var(--accent)">${_fmtInr(w.net_amount)}</strong></td>
            <td><span class="${_payBadgeClass(apSt)}">${w.work_completed ? 'Completed · ' : ''}${escapeHtml(apSt)}</span></td>
            <td><span class="${_payBadgeClass(paySt)}">${escapeHtml(paySt)}</span></td>
            <td>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                ${canApprove ? `<button class="btn-secondary" style="padding:5px 10px;font-size:0.74rem" onclick="approveAdminWage(${Number(w.id)})">✓ Approve</button>` : ''}
                ${canPay ? `<button class="confirm-btn" onclick="initiateAdminPayment(${Number(w.id)})">${payActionLabel}</button>` : ''}
                ${!canPay && w.status !== 'Paid' ? `<span style="font-size:0.74rem;color:var(--muted)">${escapeHtml(w.payment_status || 'In Progress')}</span>` : ''}
              </div>
            </td>
          </tr>
        `;
      }).join('');
    }

    if (!payments.length) {
      payTbody.innerHTML = `<tr><td colspan="6" style="text-align:center;padding:30px;color:var(--muted)">No payment transactions yet.</td></tr>`;
    } else {
      payTbody.innerHTML = payments.map(p => {
        const st = p.status || 'Pending';
        const dt = p.paid_at || p.updated_at || p.created_at || '';
        return `
          <tr>
            <td><strong>${escapeHtml(p.transaction_ref || ('PAY-' + p.id))}</strong></td>
            <td>
              <div>${escapeHtml(p.worker_name || p.worker_id)}</div>
              <div style="font-size:0.74rem;color:var(--muted)">${escapeHtml(p.job_title || p.job_id || '')}</div>
            </td>
            <td><strong>${_fmtInr(p.amount)}</strong></td>
            <td>
              <div>${escapeHtml(p.payment_method || 'Razorpay')}</div>
              <div style="font-size:0.72rem;color:var(--muted)">${escapeHtml(p.gateway_order_id || 'Awaiting order')}</div>
            </td>
            <td><span class="${_payBadgeClass(st)}">${escapeHtml(st)}</span></td>
            <td>
              <div style="font-size:0.78rem">${escapeHtml(dt)}</div>
              ${p.failure_reason ? `<div style="font-size:0.72rem;color:var(--danger)">${escapeHtml(p.failure_reason)}</div>` : ''}
            </td>
          </tr>
        `;
      }).join('');
    }
  } catch (err) {
    wagesTbody.innerHTML = `<tr><td colspan="7" style="text-align:center;padding:30px;color:var(--danger)">Unable to load wage &amp; payment records.</td></tr>`;
  }
}

async function onAdminWageJobChange() {
  const jobId = document.getElementById('adminWageJobSelect')?.value || '';
  const workerSel = document.getElementById('adminWageWorkerSelect');
  const dailyInp = document.getElementById('adminWageDailyInput');
  if (!workerSel) return;

  if (!jobId) {
    workerSel.innerHTML = `<option value="">Select Worker</option>`;
    cachedEmployerWageWorkers = [];
    updateAdminWagePreview();
    return;
  }

  const jobObj = cachedEmployerWageJobs.find(j => j.id === jobId);
  if (jobObj && dailyInp && !dailyInp.value) {
    const parsed = parseFloat(String(jobObj.daily_wage || '').replace(/[^\d.]/g, ''));
    if (!Number.isNaN(parsed) && parsed > 0) dailyInp.value = String(parsed);
  }

  try {
    const jobDetail = await window.api.getJob(jobId);
    const workers = (jobDetail.workers || []).filter(w =>
      ['Accepted', 'Confirmed', 'Completed', 'Applied', 'Pending'].includes(w.application_status)
    );
    cachedEmployerWageWorkers = workers;
    const prevW = workerSel.value;
    workerSel.innerHTML = `<option value="">Select Worker</option>` + workers.map(w =>
      `<option value="${escapeHtml(w.id)}">${escapeHtml(w.name)} (${escapeHtml(w.application_status || '')})</option>`
    ).join('');
    if (prevW) workerSel.value = prevW;
    onAdminWageWorkerChange();
  } catch {
    workerSel.innerHTML = `<option value="">Unable to load job workers</option>`;
  }
}

function onAdminWageWorkerChange() {
  const workerId = document.getElementById('adminWageWorkerSelect')?.value || '';
  const dailyInp = document.getElementById('adminWageDailyInput');
  const jobId = document.getElementById('adminWageJobSelect')?.value || '';
  const wObj = cachedEmployerWageWorkers.find(w => w.id === workerId);
  const jobObj = cachedEmployerWageJobs.find(j => j.id === jobId);
  if (dailyInp) {
    const rate = (wObj && wObj.agreed_daily_wage) || parseFloat(String((jobObj && jobObj.daily_wage) || '').replace(/[^\d.]/g, ''));
    if (rate && !Number.isNaN(Number(rate))) {
      dailyInp.value = String(rate);
    }
  }
  updateAdminWagePreview();
}

function updateAdminWagePreview() {
  const dw = parseFloat(document.getElementById('adminWageDailyInput')?.value || '0') || 0;
  const days = parseFloat(document.getElementById('adminWageDaysInput')?.value || '1') || 0;
  const bonus = parseFloat(document.getElementById('adminWageBonusInput')?.value || '0') || 0;
  const ded = parseFloat(document.getElementById('adminWageDeductInput')?.value || '0') || 0;
  const net = Math.max(0, Math.round((dw * days + bonus - ded) * 100) / 100);
  const el = document.getElementById('adminWageNetPreview');
  if (el) el.textContent = _fmtInr(net);
}

async function submitAdminWageRecord() {
  const jobId = document.getElementById('adminWageJobSelect')?.value || '';
  const workerId = document.getElementById('adminWageWorkerSelect')?.value || '';
  const workDate = document.getElementById('adminWageDateInput')?.value || '';
  const dailyWage = parseFloat(document.getElementById('adminWageDailyInput')?.value || '0');
  const daysWorked = parseFloat(document.getElementById('adminWageDaysInput')?.value || '1');
  const bonusAmount = parseFloat(document.getElementById('adminWageBonusInput')?.value || '0') || 0;
  const deductionAmount = parseFloat(document.getElementById('adminWageDeductInput')?.value || '0') || 0;
  const notes = (document.getElementById('adminWageNotesInput')?.value || '').trim();
  const approve = Boolean(document.getElementById('adminWageApproveCheck')?.checked);

  if (!jobId || !workerId || !workDate || !dailyWage || dailyWage <= 0) {
    showToast('⚠️ Select a job, worker, work date, and valid daily wage.');
    return;
  }

  try {
    await window.api.createWageRecord({
      job_id: jobId,
      worker_id: workerId,
      work_date: workDate,
      daily_wage: dailyWage,
      days_worked: daysWorked,
      bonus_amount: bonusAmount,
      deduction_amount: deductionAmount,
      work_completed: approve,
      approval_status: approve ? 'Approved' : 'Pending',
      notes
    });
    showToast('✓ Wage record saved and calculated.');
    loadAdminWagesPage();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not save wage record'}`);
  }
}

async function syncAdminWagesFromAttendance() {
  const jobId = document.getElementById('adminWageJobSelect')?.value || '';
  if (!jobId) {
    showToast('⚠️ Select a job posting first to calculate wages from approved attendance.');
    return;
  }
  try {
    const res = await window.api.calculateJobWages(jobId);
    showToast(`✓ Calculated/updated ${res.processed || 0} wage record(s) from approved attendance.`);
    loadAdminWagesPage();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not calculate wages from attendance'}`);
  }
}

async function approveAdminWage(wageId) {
  try {
    await window.api.approveWage(wageId, true, 'Work completed & wage approved by employer');
    showToast('✓ Completed work & wage approved (worker notified).');
    loadAdminWagesPage();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not approve wage'}`);
  }
}

function _loadRazorpayCheckoutScript() {
  if (typeof window.Razorpay === 'function') return Promise.resolve();
  return new Promise((resolve, reject) => {
    const s = document.createElement('script');
    s.src = 'https://checkout.razorpay.com/v1/checkout.js';
    s.async = true;
    s.onload = () => resolve();
    s.onerror = () => reject(new Error('Could not load Razorpay Checkout script.'));
    document.head.appendChild(s);
  });
}

async function initiateAdminPayment(wageId) {
  try {
    const res = await window.api.initiatePayment(wageId, 'Razorpay', true);
    const payment = res.payment;
    const gw = res.gateway || {};
    const order = res.order;

    if (!gw.configured || !order || !gw.key_id) {
      if (gw.mode === 'live_blocked') {
        showToast(`⚠️ ${res.gateway_error || 'Live payments are disabled (PAYMENT_ALLOW_LIVE=false).'}`);
      } else {
        showToast(`ℹ️ Payment ${payment.transaction_ref} recorded as Pending. ${res.gateway_error || 'Payment gateway credentials are not configured yet on the server.'}`);
      }
      loadAdminWagesPage();
      return;
    }

    await _loadRazorpayCheckoutScript();
    const rzp = new window.Razorpay({
      key: gw.key_id,
      amount: order.amount,
      currency: order.currency || 'INR',
      name: 'Labour Link',
      description: `Wage Payout (${payment.transaction_ref})`,
      order_id: order.id,
      handler: async function (response) {
        try {
          const vRes = await window.api.verifyPayment(payment.id, {
            razorpay_order_id: response.razorpay_order_id,
            razorpay_payment_id: response.razorpay_payment_id,
            razorpay_signature: response.razorpay_signature
          });
          if (vRes.verified) {
            showToast(`✅ Payment ${payment.transaction_ref} verified & marked Paid!`);
          } else {
            showToast(`⚠️ Payment verification failed: ${vRes.error || 'Invalid signature'}`);
          }
        } catch (vErr) {
          showToast(`⚠️ Verification error: ${vErr.message}`);
        }
        loadAdminWagesPage();
      },
      modal: {
        ondismiss: async function () {
          try {
            await window.api.failPayment(payment.id, 'Checkout dismissed before completion');
          } catch {}
          showToast(`ℹ️ Payment ${payment.transaction_ref} cancelled before verification.`);
          loadAdminWagesPage();
        }
      }
    });
    rzp.on('payment.failed', async function (resp) {
      const reason = (resp && resp.error && resp.error.description) || 'Payment failed at Razorpay gateway';
      try {
        await window.api.failPayment(payment.id, reason);
      } catch {}
      showToast(`⚠️ Payment failed: ${reason}`);
      loadAdminWagesPage();
    });
    rzp.open();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not initiate payment'}`);
    loadAdminWagesPage();
  }
}

// --- STAGE 3: RATINGS, REVIEWS & DOCUMENT VERIFICATION UI ---

function openReviewModal(targetType, targetId, targetName, jobId, jobTitle) {
  const modal = document.getElementById('reviewModal');
  if (!modal) return;
  document.getElementById('reviewTargetType').value = targetType;
  document.getElementById('reviewTargetId').value = targetId;
  document.getElementById('reviewJobId').value = jobId;
  document.getElementById('reviewCommentInput').value = '';
  document.getElementById('reviewModalTitle').textContent = `Rate ${targetName || targetType}`;
  document.getElementById('reviewModalSub').textContent = `Completed Job: ${jobTitle || jobId}`;
  selectReviewStar(5);
  modal.classList.add('show');
}

function closeReviewModal() {
  document.getElementById('reviewModal')?.classList.remove('show');
}

function selectReviewStar(val) {
  const num = Math.max(1, Math.min(5, Number(val) || 5));
  const inp = document.getElementById('reviewRatingValue');
  if (inp) inp.value = String(num);
  document.querySelectorAll('#reviewStarButtons button').forEach(btn => {
    const s = Number(btn.getAttribute('data-star'));
    const active = s <= num;
    btn.style.borderColor = active ? 'var(--accent)' : 'var(--border)';
    btn.style.color = active ? 'var(--accent)' : 'var(--muted)';
    btn.style.fontWeight = active ? '700' : '500';
  });
}

async function submitReviewFromModal() {
  const targetType = document.getElementById('reviewTargetType')?.value;
  const targetId = document.getElementById('reviewTargetId')?.value;
  const jobId = document.getElementById('reviewJobId')?.value;
  const rating = Number(document.getElementById('reviewRatingValue')?.value || 5);
  const comment = (document.getElementById('reviewCommentInput')?.value || '').trim();

  if (!targetType || !targetId || !jobId) {
    showToast('⚠️ Completed job information missing.');
    return;
  }
  try {
    await window.api.submitReview({
      target_type: targetType,
      target_id: targetId,
      job_id: jobId,
      rating,
      comment
    });
    closeReviewModal();
    showToast('⭐ Verified review submitted! Ratings updated.');
    if (currentRole === 'worker') loadWorkerMyWork();
    if (currentRole === 'admin') {
      loadEmployerApplications();
      loadAdminRegisteredWorkers();
    }
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not submit review'}`);
  }
}

async function openReviewsListModal(targetType, targetId, targetName) {
  const modal = document.getElementById('reviewsListModal');
  const body = document.getElementById('reviewsListBody');
  if (!modal || !body) return;
  document.getElementById('reviewsListTitle').textContent = `⭐ Reviews for ${targetName || targetType}`;
  body.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">Loading verified reviews...</div>`;
  modal.classList.add('show');

  try {
    const revs = await window.api.getReviews({ target_type: targetType, target_id: targetId });
    if (!revs.length) {
      body.innerHTML = `<div style="text-align:center;padding:24px;color:var(--muted)">No visible reviews recorded yet.</div>`;
      return;
    }
    body.innerHTML = revs.map(r => {
      const stars = '★'.repeat(Number(r.rating || 0)) + '☆'.repeat(Math.max(0, 5 - Number(r.rating || 0)));
      return `
        <div class="job-card" style="padding:12px">
          <div>
            <div style="font-weight:700">
              <span style="color:var(--accent)">${stars}</span> (${Number(r.rating)}/5) · ${escapeHtml(r.reviewer_name || 'Verified User')}
            </div>
            <div style="font-size:0.78rem;color:var(--muted);margin-top:3px">
              Job: ${escapeHtml(r.job_title || r.job_id || 'Completed Assignment')} · ${escapeHtml(r.created_at || '')}
            </div>
            ${r.comment ? `<div style="font-size:0.84rem;margin-top:6px">“${escapeHtml(r.comment)}”</div>` : ''}
          </div>
        </div>
      `;
    }).join('');
  } catch (err) {
    body.innerHTML = `<div style="text-align:center;padding:24px;color:var(--danger)">Unable to load reviews.</div>`;
  }
}

function closeReviewsListModal() {
  document.getElementById('reviewsListModal')?.classList.remove('show');
}

function _renderVerificationsList(containerId, docs) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!docs || !docs.length) {
    el.innerHTML = `<div style="font-size:0.8rem;color:var(--muted)">No documents submitted yet.</div>`;
    return;
  }
  el.innerHTML = docs.map(d => {
    const stClass = d.status === 'Verified' ? 'att-badge-ok' : (d.status === 'Rejected' ? 'att-badge-bad' : 'att-badge-warn');
    const tail = d.doc_number_masked ? ` · ${escapeHtml(d.doc_number_masked)}` : '';
    const fileUrl = window.api.getVerificationFileUrl(Number(d.id));
    return `
      <div class="job-card" style="padding:10px 14px">
        <div>
          <div style="font-weight:700;font-size:0.88rem">
            ${escapeHtml(d.doc_type.replace(/_/g, ' '))}${tail}
            <span class="${stClass}" style="margin-left:6px">${escapeHtml(d.status)}</span>
          </div>
          <div style="font-size:0.75rem;color:var(--muted);margin-top:2px">
            ${escapeHtml(d.original_filename)} · Submitted ${escapeHtml(d.created_at || '')}
          </div>
          ${d.rejection_reason ? `<div style="font-size:0.75rem;color:var(--danger);margin-top:4px">Reason: ${escapeHtml(d.rejection_reason)}</div>` : ''}
        </div>
        <div>
          <a class="btn-secondary" href="${escapeHtml(fileUrl)}" target="_blank" rel="noopener noreferrer" style="padding:5px 10px;font-size:0.74rem;text-decoration:none">👁 View My Document</a>
        </div>
      </div>
    `;
  }).join('');
}

async function loadWorkerVerifications() {
  const container = document.getElementById('workerVerificationsList');
  if (!container) return;
  if (!currentWorkerSession || !currentWorkerSession.id || String(currentWorkerSession.id).startsWith('PENDING-')) {
    container.innerHTML = `<div style="font-size:0.8rem;color:var(--muted)">Complete Step 1–5 registration above to submit verification documents.</div>`;
    return;
  }
  try {
    const docs = await window.api.getMyVerifications();
    _renderVerificationsList('workerVerificationsList', docs);
  } catch {
    container.innerHTML = `<div style="font-size:0.8rem;color:var(--muted)">Sign in to view document verification status.</div>`;
  }
}

async function loadEmployerVerifications() {
  const container = document.getElementById('employerVerificationsList');
  if (!container || !currentAdminSession || !currentAdminSession.id) return;
  try {
    const docs = await window.api.getMyVerifications();
    _renderVerificationsList('employerVerificationsList', docs);
  } catch {
    container.innerHTML = `<div style="font-size:0.8rem;color:var(--muted)">Unable to load business verification documents.</div>`;
  }
}

async function uploadVerificationFromUi(roleKind) {
  const isEmployer = roleKind === 'employer';
  const fileInp = document.getElementById(isEmployer ? 'employerDocFile' : 'workerDocFile');
  const typeSel = document.getElementById(isEmployer ? 'employerDocType' : 'workerDocType');
  const numInp = document.getElementById(isEmployer ? 'employerDocNumber' : 'workerDocNumber');
  const catSel = document.getElementById('workerDocCategory');

  const file = fileInp?.files?.[0];
  if (!file) {
    showToast('⚠️ Choose a JPG, PNG, WEBP, or PDF file to upload.');
    return;
  }
  if (file.size > 5 * 1024 * 1024) {
    showToast('⚠️ File exceeds maximum 5 MB limit.');
    return;
  }

  const fd = new FormData();
  fd.append('document', file);
  fd.append('doc_category', isEmployer ? 'business' : (catSel?.value || 'identity'));
  fd.append('doc_type', typeSel?.value || (isEmployer ? 'gst_certificate' : 'aadhaar_card'));
  if (numInp && numInp.value.trim()) {
    fd.append('doc_number', numInp.value.trim());
  }

  try {
    await window.api.uploadVerificationDocument(fd);
    if (fileInp) fileInp.value = '';
    if (numInp) numInp.value = '';
    showToast('✓ Document securely uploaded for Platform Admin review.');
    if (isEmployer) loadEmployerVerifications();
    else loadWorkerVerifications();
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Document upload failed'}`);
  }
}

// --- STAGE 4: COMPLAINT SUBMISSION, EVIDENCE & TRACKING ---

function openComplaintPrefill(roleKind, defaultCategory = 'Fake Job', jobId = '', paymentId = '') {
  const isEmployer = roleKind === 'employer';
  if (isEmployer) {
    showAdminPage('complaints');
  } else {
    switchWorkerTab('complaints');
  }
  setTimeout(async () => {
    await loadUserComplaints(roleKind);
    const catSel = document.getElementById(isEmployer ? 'employerCmpCategory' : 'workerCmpCategory');
    const jobSel = document.getElementById(isEmployer ? 'employerCmpJobSelect' : 'workerCmpJobSelect');
    const paySel = document.getElementById(isEmployer ? 'employerCmpPaymentSelect' : 'workerCmpPaymentSelect');
    if (catSel && defaultCategory) catSel.value = defaultCategory;
    if (jobSel && jobId) jobSel.value = jobId;
    if (paySel && paymentId) paySel.value = `payment:${paymentId}`;
  }, 50);
}

async function loadUserComplaints(roleKind) {
  const isEmployer = roleKind === 'employer';
  const listEl = document.getElementById(isEmployer ? 'employerComplaintsList' : 'workerComplaintsList');
  const jobSel = document.getElementById(isEmployer ? 'employerCmpJobSelect' : 'workerCmpJobSelect');
  const paySel = document.getElementById(isEmployer ? 'employerCmpPaymentSelect' : 'workerCmpPaymentSelect');
  if (!listEl) return;

  const hasAccount = isEmployer
    ? Boolean(currentAdminSession && currentAdminSession.id)
    : Boolean(currentWorkerSession && currentWorkerSession.id && !String(currentWorkerSession.id).startsWith('PENDING-'));
  if (!hasAccount) {
    listEl.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">Complete your registration first to submit and track complaints.</div>`;
    return;
  }

  try {
    const [complaints, jobsList, paymentsList, wagesList] = await Promise.all([
      window.api.getComplaints(),
      isEmployer
        ? window.api.getJobs({ mine: true }).catch(() => [])
        : window.api.getJobs().catch(() => []),
      window.api.getPayments().catch(() => []),
      window.api.getWages().catch(() => [])
    ]);

    if (jobSel) {
      const prev = jobSel.value;
      const opts = [`<option value="">None / General Complaint</option>`];
      (Array.isArray(jobsList) ? jobsList : []).forEach(j => {
        opts.push(`<option value="${escapeHtml(j.id)}">${escapeHtml(j.job_title || j.work_type)} (${escapeHtml(j.id)})</option>`);
      });
      jobSel.innerHTML = opts.join('');
      if (prev) jobSel.value = prev;
    }

    if (paySel) {
      const prev = paySel.value;
      const opts = [`<option value="">None</option>`];
      (Array.isArray(paymentsList) ? paymentsList : []).forEach(p => {
        opts.push(`<option value="payment:${Number(p.id)}">Payment ${escapeHtml(p.transaction_ref || ('PAY-' + p.id))} · ₹${escapeHtml(p.amount)} (${escapeHtml(p.status)})</option>`);
      });
      (Array.isArray(wagesList) ? wagesList : []).forEach(w => {
        opts.push(`<option value="wage:${Number(w.id)}">Wage #${Number(w.id)} · ${escapeHtml(w.job_title || w.job_id)} · ₹${escapeHtml(w.net_amount)} (${escapeHtml(w.work_date)})</option>`);
      });
      paySel.innerHTML = opts.join('');
      if (prev) paySel.value = prev;
    }

    if (!Array.isArray(complaints) || !complaints.length) {
      listEl.innerHTML = `<div style="text-align:center;padding:28px;color:var(--muted)">You have not submitted any complaints yet.</div>`;
      return;
    }

    listEl.innerHTML = complaints.map(c => {
      const cid = Number(c.id);
      const code = escapeHtml(c.complaint_code || `CMP-${100000 + cid}`);
      const st = c.display_status || (c.status === 'Open' ? 'Submitted' : c.status);
      const badgeCls = _cmpStatusBadgeClass(st);
      const evHtml = (c.evidence || []).map(ev => `
        <a class="btn-secondary" href="${escapeHtml(window.api.getComplaintEvidenceUrl(Number(ev.id)))}" target="_blank" rel="noopener noreferrer" style="padding:4px 9px;font-size:0.74rem;text-decoration:none">
          📎 ${escapeHtml(ev.original_filename)}
        </a>
      `).join(' ');
      const canAddMore = !['Resolved', 'Rejected'].includes(st);
      return `
        <div class="job-card" style="margin-bottom:10px;align-items:flex-start">
          <div style="flex:1">
            <div style="font-family:'Syne',sans-serif;font-weight:700;font-size:0.98rem">
              <span style="color:var(--accent)">${code}</span> · ${escapeHtml(c.category)}
              <span class="${badgeCls}" style="margin-left:8px">${escapeHtml(st)}</span>
            </div>
            <div style="font-size:0.84rem;color:var(--text);margin-top:6px">${escapeHtml(c.description)}</div>
            <div style="font-size:0.76rem;color:var(--muted);margin-top:5px">
              Submitted: ${escapeHtml(c.created_at || '')}
              ${c.job_id ? ` · Job: ${escapeHtml(c.job_title || c.job_id)}` : ''}
              ${c.payment_ref ? ` · Payment: ${escapeHtml(c.payment_ref)}` : ''}
            </div>
            ${evHtml ? `<div style="margin-top:8px;display:flex;gap:6px;flex-wrap:wrap">${evHtml}</div>` : ''}
            ${c.resolution_notes ? `<div style="font-size:0.78rem;color:var(--accent2);margin-top:8px">Admin Resolution Notes: ${escapeHtml(c.resolution_notes)}</div>` : ''}
          </div>
          ${canAddMore ? `
            <div style="display:flex;flex-direction:column;gap:6px;align-items:flex-end">
              <input type="file" id="extraCmpEv_${cid}" accept=".jpg,.jpeg,.png,.webp,.pdf" style="max-width:210px;font-size:0.74rem">
              <button type="button" class="btn-secondary" style="padding:5px 10px;font-size:0.76rem" onclick="uploadExtraComplaintEvidence(${cid}, '${escapeHtml(roleKind)}')">📎 Attach Evidence</button>
            </div>
          ` : ''}
        </div>
      `;
    }).join('');
  } catch (err) {
    listEl.innerHTML = `<div style="text-align:center;padding:28px;color:var(--danger)">Unable to load complaints.</div>`;
  }
}

async function submitComplaintFromUi(roleKind) {
  const isEmployer = roleKind === 'employer';
  const cat = document.getElementById(isEmployer ? 'employerCmpCategory' : 'workerCmpCategory')?.value || '';
  const jobId = document.getElementById(isEmployer ? 'employerCmpJobSelect' : 'workerCmpJobSelect')?.value || '';
  const relPayVal = document.getElementById(isEmployer ? 'employerCmpPaymentSelect' : 'workerCmpPaymentSelect')?.value || '';
  const descInp = document.getElementById(isEmployer ? 'employerCmpDescription' : 'workerCmpDescription');
  const evInp = document.getElementById(isEmployer ? 'employerCmpEvidenceFile' : 'workerCmpEvidenceFile');
  const description = (descInp?.value || '').trim();

  if (!cat || !description) {
    showToast('⚠️ Please select a category and enter a clear complaint description.');
    return;
  }

  const evFile = evInp?.files?.[0];
  if (evFile && evFile.size > 5 * 1024 * 1024) {
    showToast('⚠️ Evidence file exceeds 5 MB limit.');
    return;
  }

  const payload = { category: cat, description };
  if (jobId) payload.job_id = jobId;
  if (relPayVal.startsWith('payment:')) {
    payload.payment_id = Number(relPayVal.split(':')[1]);
  } else if (relPayVal.startsWith('wage:')) {
    payload.wage_id = Number(relPayVal.split(':')[1]);
  }

  try {
    const res = await window.api.submitComplaint(payload);
    const cmp = res.complaint || {};
    if (evFile && cmp.id) {
      const fd = new FormData();
      fd.append('evidence', evFile);
      await window.api.uploadComplaintEvidence(cmp.id, fd);
    }
    if (descInp) descInp.value = '';
    if (evInp) evInp.value = '';
    showToast(`✓ Complaint ${cmp.complaint_code || ''} submitted successfully.`);
    loadUserComplaints(roleKind);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Could not submit complaint'}`);
  }
}

async function uploadExtraComplaintEvidence(complaintId, roleKind) {
  const inp = document.getElementById(`extraCmpEv_${complaintId}`);
  const file = inp?.files?.[0];
  if (!file) {
    showToast('⚠️ Select a JPG, PNG, WEBP, or PDF file to attach.');
    return;
  }
  if (file.size > 5 * 1024 * 1024) {
    showToast('⚠️ File exceeds 5 MB limit.');
    return;
  }
  const fd = new FormData();
  fd.append('evidence', file);
  try {
    await window.api.uploadComplaintEvidence(complaintId, fd);
    showToast('✓ Supporting evidence attached securely.');
    loadUserComplaints(roleKind);
  } catch (err) {
    showToast(`⚠️ ${err.message || 'Evidence upload failed'}`);
  }
}




