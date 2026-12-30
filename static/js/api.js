// Labour Link REST Client & Real-Time SSE + Polling Synchronization Hub

class ApiClient {
  constructor() {
    this.baseUrl = window.location.origin;
    this.lastNotifId = 0;
    this.seenNotifIds = new Set();
    this.pollTimer = null;
    this.eventSource = null;
    this.reconnectTimer = null;
    this.retryAttempt = 0;
    this.activeSyncRole = null;
    this.connectionMode = 'idle';
    this.csrfToken = null;
    this.listeners = {
      worker_registered: [],
      worker_applied: [],
      application_withdrawn: [],
      application_accepted: [],
      application_rejected: [],
      application_status: [],
      job_posted: [],
      job_matched: [],
      schedule_changed: [],
      job_invitation: [],
      invitation_accepted: [],
      invitation_declined: [],
      job_reminder: [],
      job_completed: [],
      worker_confirmed: [],
      wage_approved: [],
      payment_pending: [],
      payment_processing: [],
      payment_paid: [],
      payment_failed: [],
      review_received: [],
      review_moderated: [],
      verification_verified: [],
      verification_rejected: [],
      complaint_submitted: [],
      complaint_updated: [],
      account_suspended: [],
      account_restored: [],
      job_moderated: [],
      connection: [],
      any: []
    };
  }

  getCookie(name) {
    const match = document.cookie.match(new RegExp('(?:^|; )' + name + '=([^;]*)'));
    return match ? decodeURIComponent(match[1]) : null;
  }

  getActiveCsrfToken() {
    return this.getCookie('ll_csrf') || this.csrfToken || '';
  }

  async ensureCsrfToken() {
    const existing = this.getActiveCsrfToken();
    if (existing) return existing;
    try {
      const res = await this.request('/api/auth/csrf-token', { method: 'GET' });
      if (res && res.csrf_token) this.csrfToken = res.csrf_token;
      return this.csrfToken || '';
    } catch {
      return '';
    }
  }

  async request(endpoint, options = {}) {
    const url = `${this.baseUrl}${endpoint}`;
    const method = (options.method || 'GET').toUpperCase();
    const isWrite = ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method);
    const isFormData = (typeof FormData !== 'undefined') && (options.body instanceof FormData);

    const defaultHeaders = {
      'Accept': 'application/json'
    };
    if (!isFormData) {
      defaultHeaders['Content-Type'] = 'application/json';
    }

    if (isWrite) {
      let csrf = this.getActiveCsrfToken();
      if (!csrf && endpoint !== '/api/auth/csrf-token') {
        csrf = await this.ensureCsrfToken();
      }
      if (csrf) {
        defaultHeaders['X-CSRF-Token'] = csrf;
      }
    }

    options.headers = { ...defaultHeaders, ...options.headers };
    options.credentials = 'same-origin';

    try {
      const response = await fetch(url, options);
      const contentType = response.headers.get('content-type') || '';

      let data;
      if (contentType.includes('application/json')) {
        data = await response.json();
      } else {
        const text = await response.text();
        try {
          data = JSON.parse(text);
        } catch {
          data = {
            error: response.status >= 500
              ? 'Server is starting up or updating. Please try again in a few seconds.'
              : `Server error (${response.status})`
          };
        }
      }

      if (data && data.csrf_token) {
        this.csrfToken = data.csrf_token;
      }

      if (!response.ok) {
        if (response.status === 401 && !endpoint.startsWith('/api/auth/')) {
          localStorage.removeItem('dailywork_worker_user');
          localStorage.removeItem('dailywork_admin_user');
          localStorage.removeItem('labourlink_platform_admin');
        }
        throw new Error(data.error || data.message || `Request failed (${response.status})`);
      }
      return data;
    } catch (err) {
      console.error(`API Error [${endpoint}]:`, err);
      throw err;
    }
  }

  // --- SESSION & AUTHENTICATION ---
  getSession() {
    return this.request('/api/auth/session');
  }

  logout() {
    this.stopLiveSync();
    return this.request('/api/auth/logout', { method: 'POST' });
  }

  sendOtp(mobile, purpose = 'auth') {
    return this.request('/api/auth/send-otp', {
      method: 'POST',
      body: JSON.stringify({ mobile, purpose })
    });
  }

  verifyOtp(mobile, otp, role = 'worker', purpose = 'auth') {
    return this.request('/api/auth/verify-otp', {
      method: 'POST',
      body: JSON.stringify({ mobile, otp, role, purpose })
    });
  }

  adminLogin(mobile, password = null, otp = null) {
    return this.request('/api/auth/admin/login', {
      method: 'POST',
      body: JSON.stringify({ mobile, password, otp })
    });
  }

  adminRegister(data) {
    return this.request('/api/auth/admin/register', {
      method: 'POST',
      body: JSON.stringify(data)
    });
  }

  requestPasswordReset(mobile, role = 'employer') {
    return this.request('/api/auth/forgot-password/request', {
      method: 'POST',
      body: JSON.stringify({ mobile, role })
    });
  }

  resetPassword(mobile, otp, newPassword, role = 'employer') {
    return this.request('/api/auth/forgot-password/reset', {
      method: 'POST',
      body: JSON.stringify({ mobile, otp, new_password: newPassword, role })
    });
  }

  platformAdminLogin(mobile, password) {
    return this.request('/api/platform-admin/login', {
      method: 'POST',
      body: JSON.stringify({ mobile, password })
    });
  }

  getPlatformAdminOverview() {
    return this.request('/api/platform-admin/overview');
  }

  getPlatformAdminIntegrations() {
    return this.request('/api/platform-admin/integrations');
  }

  testPlatformAdminIntegrations(integration = 'all') {
    return this.request('/api/platform-admin/integrations/test', {
      method: 'POST',
      body: JSON.stringify({ integration })
    });
  }

  resolveComplaint(complaintId, resolutionNotes, status = 'Resolved') {
    return this.request(`/api/complaints/${complaintId}`, {
      method: 'PATCH',
      body: JSON.stringify({ resolution_notes: resolutionNotes, status })
    });
  }

  updateAdminProfile(data) {
    return this.request('/api/admin/profile', {
      method: 'PUT',
      body: JSON.stringify(data)
    });
  }

  broadcastWorkers(title, message) {
    return this.request('/api/admin/broadcast', {
      method: 'POST',
      body: JSON.stringify({ title, message })
    });
  }

  getHealth() {
    return this.request('/api/health');
  }

  // --- GEOCODING ---
  geocodeAddress(payload) {
    return this.request('/api/location/geocode', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  getProviderStatus() {
    return this.request('/api/location/providers');
  }

  // --- WORKERS ---
  getWorkers(query = '', trade = '', status = '', geo = {}) {
    const params = new URLSearchParams();
    if (query) params.append('q', query);
    if (trade) params.append('trade', trade);
    if (status) params.append('status', status);
    if (geo && geo.job_id) params.append('job_id', geo.job_id);
    if (geo && geo.lat !== undefined && geo.lat !== null) params.append('lat', geo.lat);
    if (geo && geo.lng !== undefined && geo.lng !== null) params.append('lng', geo.lng);
    if (geo && geo.radius_km) params.append('radius_km', geo.radius_km);
    return this.request(`/api/workers?${params.toString()}`);
  }

  getWorker(workerId) {
    return this.request(`/api/workers/${workerId}`);
  }

  registerWorker(workerData) {
    return this.request('/api/workers', {
      method: 'POST',
      body: JSON.stringify(workerData)
    });
  }

  updateWorker(workerId, workerData) {
    return this.request(`/api/workers/${workerId}`, {
      method: 'PUT',
      body: JSON.stringify(workerData)
    });
  }

  confirmWorkerDirect(workerId) {
    return this.request(`/api/workers/${workerId}/confirm`, {
      method: 'POST'
    });
  }

  getWorkerApplications(workerId) {
    return this.request(`/api/workers/${workerId}/applications`);
  }

  getWorkerHistory(workerId) {
    return this.request(`/api/workers/${workerId}/history`);
  }

  getWorkerInvitations(workerId) {
    return this.request(`/api/workers/${workerId}/invitations`);
  }

  respondInvitation(inviteId, decision) {
    return this.request(`/api/invitations/${inviteId}/respond`, {
      method: 'POST',
      body: JSON.stringify({ decision })
    });
  }

  // --- JOBS ---
  getJobs(filters = '') {
    const params = new URLSearchParams();
    if (typeof filters === 'string') {
      if (filters) params.append('status', filters);
    } else if (filters && typeof filters === 'object') {
      if (filters.status) params.append('status', filters.status);
      if (filters.q) params.append('q', filters.q);
      if (filters.location) params.append('location', filters.location);
      if (filters.skill) params.append('skill', filters.skill);
      if (filters.mine) params.append('mine', 'true');
      if (filters.lat !== undefined && filters.lat !== null) params.append('lat', filters.lat);
      if (filters.lng !== undefined && filters.lng !== null) params.append('lng', filters.lng);
      if (filters.radius_km !== undefined && filters.radius_km !== null && filters.radius_km !== '') {
        params.append('radius_km', filters.radius_km);
      }
    }
    return this.request(`/api/jobs?${params.toString()}`);
  }

  getJob(jobId) {
    return this.request(`/api/jobs/${jobId}`);
  }

  postJob(jobData) {
    return this.request('/api/jobs', {
      method: 'POST',
      body: JSON.stringify(jobData)
    });
  }

  updateJob(jobId, data) {
    return this.request(`/api/jobs/${jobId}`, {
      method: 'PUT',
      body: JSON.stringify(data)
    });
  }

  completeJob(jobId) {
    return this.request(`/api/jobs/${jobId}/complete`, {
      method: 'POST'
    });
  }

  deleteJob(jobId) {
    return this.request(`/api/jobs/${jobId}`, {
      method: 'DELETE'
    });
  }

  inviteWorkerToJob(jobId, workerId, message = '') {
    return this.request(`/api/jobs/${jobId}/invite`, {
      method: 'POST',
      body: JSON.stringify({ worker_id: workerId, message })
    });
  }

  applyJob(jobId, workerId) {
    return this.request(`/api/jobs/${jobId}/apply`, {
      method: 'POST',
      body: JSON.stringify({ worker_id: workerId })
    });
  }

  getEmployerApplications(jobId = '', status = '') {
    const params = new URLSearchParams();
    if (jobId) params.append('job_id', jobId);
    if (status) params.append('status', status);
    return this.request(`/api/employer/applications?${params.toString()}`);
  }

  decideApplication(appId, status, note = '', agreedDailyWage = null) {
    const payload = { status, note };
    if (agreedDailyWage !== null && agreedDailyWage !== undefined && agreedDailyWage !== '') {
      payload.agreed_daily_wage = Number(agreedDailyWage);
    }
    return this.request(`/api/applications/${appId}/decision`, {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  withdrawApplication(appId) {
    return this.request(`/api/applications/${appId}/withdraw`, {
      method: 'POST'
    });
  }

  confirmWorker(jobId, workerId, agreedDailyWage = null) {
    const body = {};
    if (agreedDailyWage !== null && agreedDailyWage !== undefined && agreedDailyWage !== '') {
      body.agreed_daily_wage = Number(agreedDailyWage);
    }
    return this.request(`/api/jobs/${jobId}/workers/${workerId}/confirm`, {
      method: 'POST',
      body: JSON.stringify(body)
    });
  }

  // --- STATS ---
  getStats(scope = '') {
    const q = scope ? `?scope=${encodeURIComponent(scope)}` : '';
    return this.request(`/api/stats${q}`);
  }

  // --- NOTIFICATIONS, SSE REAL-TIME STREAM & POLLING FALLBACK ---
  getNotifications(sinceId = 0, type = 'admin', unreadOnly = false) {
    const params = new URLSearchParams({
      since: String(sinceId || 0),
      type: type || 'admin'
    });
    if (unreadOnly) params.append('unread_only', 'true');
    return this.request(`/api/notifications?${params.toString()}`);
  }

  getNotificationSummary(unreadOnly = false, limit = 40) {
    const params = new URLSearchParams({ limit: String(limit) });
    if (unreadOnly) params.append('unread_only', 'true');
    return this.request(`/api/notifications/summary?${params.toString()}`);
  }

  markNotificationRead(notifId) {
    return this.request(`/api/notifications/${notifId}/read`, {
      method: 'POST'
    });
  }

  markAllNotificationsRead(targetRole = 'admin') {
    return this.request('/api/notifications/read-all', {
      method: 'POST',
      body: JSON.stringify({ target_role: targetRole })
    });
  }

  retryNotification(notifId) {
    return this.request(`/api/notifications/${notifId}/retry`, {
      method: 'POST'
    });
  }

  checkJobReminders(hoursAhead = 24) {
    return this.request('/api/notifications/check-reminders', {
      method: 'POST',
      body: JSON.stringify({ hours_ahead: hoursAhead })
    });
  }

  on(eventType, callback) {
    if (!this.listeners[eventType]) {
      this.listeners[eventType] = [];
    }
    this.listeners[eventType].push(callback);
  }

  _setConnectionMode(mode) {
    this.connectionMode = mode;
    (this.listeners.connection || []).forEach(cb => {
      try { cb({ mode }); } catch {}
    });
  }

  _dispatchIncomingNotification(notif, announce = true) {
    if (!notif || !notif.id) return;
    const nid = Number(notif.id);
    if (this.seenNotifIds.has(nid)) return;
    this.seenNotifIds.add(nid);
    if (nid > this.lastNotifId) {
      this.lastNotifId = nid;
    }

    if (!announce) return;

    if (window.speechEngine && typeof window.speechEngine.playNotificationSound === 'function') {
      window.speechEngine.playNotificationSound();
    }
    if (typeof showLiveAlert === 'function') {
      showLiveAlert(notif);
    }
    if (this.listeners[notif.notif_type]) {
      this.listeners[notif.notif_type].forEach(cb => {
        try { cb(notif); } catch {}
      });
    }
    (this.listeners.any || []).forEach(cb => {
      try { cb(notif); } catch {}
    });
  }

  async startLiveSync(role = 'admin') {
    this.stopLiveSync();
    this.activeSyncRole = role;
    this.lastNotifId = 0;
    this.seenNotifIds.clear();
    this.retryAttempt = 0;

    // Seed initial history cursor silently so first load updates unread badge without alert storm
    try {
      const initial = await this.getNotifications(0, role);
      if (Array.isArray(initial) && initial.length > 0) {
        const maxId = Math.max(...initial.map(n => Number(n.id) || 0));
        initial.forEach(n => this.seenNotifIds.add(Number(n.id)));
        this.lastNotifId = maxId;
      }
      this.listeners.any.forEach(cb => {
        try { cb({ _initialSync: true }); } catch {}
      });
    } catch {
      // Proceed cleanly to SSE/polling recovery
    }

    this._connectSseOrFallback(role);
  }

  _connectSseOrFallback(role) {
    if (!this.activeSyncRole || this.activeSyncRole !== role) return;

    if (typeof window.EventSource !== 'function') {
      this._startPollingFallback(role);
      return;
    }

    try {
      const streamUrl = `${this.baseUrl}/api/notifications/stream?type=${encodeURIComponent(role)}&last_id=${this.lastNotifId}`;
      const es = new EventSource(streamUrl, { withCredentials: true });
      this.eventSource = es;

      es.onopen = () => {
        this.retryAttempt = 0;
        this._setConnectionMode('sse');
        if (this.pollTimer) {
          clearInterval(this.pollTimer);
          this.pollTimer = null;
        }
      };

      es.addEventListener('notification', (ev) => {
        try {
          const notif = JSON.parse(ev.data);
          this._dispatchIncomingNotification(notif, true);
        } catch {}
      });

      es.addEventListener('chat_message', (ev) => {
        try {
          const payload = JSON.parse(ev.data);
          const msg = payload.message || payload;
          (this.listeners.chat_message || []).forEach(cb => {
            try { cb(msg); } catch {}
          });
        } catch {}
      });

      es.addEventListener('chat_read', (ev) => {
        try {
          const payload = JSON.parse(ev.data);
          const receipt = payload.receipt || payload;
          (this.listeners.chat_read || []).forEach(cb => {
            try { cb(receipt); } catch {}
          });
        } catch {}
      });

      es.onerror = () => {
        try { es.close(); } catch {}
        this.eventSource = null;
        this._setConnectionMode('reconnecting');
        // Enable polling fallback immediately so updates continue seamlessly while SSE reconnects with backoff
        this._startPollingFallback(role);
        const delayMs = Math.min(30000, 2000 * Math.pow(2, Math.min(this.retryAttempt, 4)));
        this.retryAttempt += 1;
        if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
        this.reconnectTimer = setTimeout(() => {
          this._connectSseOrFallback(role);
        }, delayMs);
      };
    } catch {
      this._startPollingFallback(role);
    }
  }

  _startPollingFallback(role) {
    if (this.pollTimer) return;
    if (this.connectionMode !== 'sse') {
      this._setConnectionMode('polling');
    }
    this.pollNotifications(role);
    this.pollTimer = setInterval(() => {
      this.pollNotifications(role);
    }, 5000);
  }

  stopLiveSync() {
    this.activeSyncRole = null;
    if (this.eventSource) {
      try { this.eventSource.close(); } catch {}
      this.eventSource = null;
    }
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.pollTimer) {
      clearInterval(this.pollTimer);
      this.pollTimer = null;
    }
    this._setConnectionMode('idle');
  }

  async pollNotifications(role) {
    try {
      const notifs = await this.getNotifications(this.lastNotifId, role);
      if (Array.isArray(notifs) && notifs.length > 0) {
        notifs.forEach(notif => {
          this._dispatchIncomingNotification(notif, true);
        });
      }
      (this.listeners.chat_poll || []).forEach(cb => {
        try { cb(); } catch {}
      });
    } catch {
      // Silently ignore transient offline polling failures until connection recovers
    }
  }

  // --- PRIVATE CHAT ---
  getChatThreads() {
    return this.request('/api/messages/conversations');
  }

  getChatThread(partnerType, partnerId, jobId = '', sinceId = 0) {
    const params = new URLSearchParams({
      partner_type: partnerType,
      partner_id: partnerId,
      since_id: String(sinceId || 0)
    });
    if (jobId) params.append('job_id', jobId);
    return this.request(`/api/messages/thread?${params.toString()}`);
  }

  sendChatMessage(receiverType, receiverId, body, jobId = '') {
    return this.request('/api/messages', {
      method: 'POST',
      body: JSON.stringify({
        receiver_type: receiverType,
        receiver_id: receiverId,
        body,
        job_id: jobId || null
      })
    });
  }

  markChatRead(partnerType, partnerId, jobId = '') {
    return this.request('/api/messages/read', {
      method: 'POST',
      body: JSON.stringify({
        partner_type: partnerType,
        partner_id: partnerId,
        job_id: jobId || null
      })
    });
  }

  // --- DIGITAL ATTENDANCE ---
  getAttendance(filters = {}) {
    const params = new URLSearchParams();
    if (filters.job_id) params.append('job_id', filters.job_id);
    if (filters.worker_id) params.append('worker_id', filters.worker_id);
    const qs = params.toString();
    return this.request(`/api/attendance${qs ? '?' + qs : ''}`);
  }

  generateAttendanceQr(jobId, workDate = '', ttlMinutes = 120) {
    return this.request('/api/attendance/qr', {
      method: 'POST',
      body: JSON.stringify({
        job_id: jobId,
        work_date: workDate || undefined,
        ttl_minutes: ttlMinutes
      })
    });
  }

  workerCheckIn(payload) {
    return this.request('/api/attendance/check-in', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  workerCheckOut(payload) {
    return this.request('/api/attendance/check-out', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  decideAttendance(attId, decision, status = '', notes = '') {
    return this.request(`/api/attendance/${attId}/decision`, {
      method: 'POST',
      body: JSON.stringify({ decision, status: status || undefined, notes })
    });
  }

  recordManualAttendance(jobId, workerId, workDate, status = 'Present', notes = '') {
    return this.request('/api/attendance', {
      method: 'POST',
      body: JSON.stringify({ job_id: jobId, worker_id: workerId, work_date: workDate, status, notes })
    });
  }

  // --- STAGE 2: WAGE MANAGEMENT & PAYMENT GATEWAY ---
  getWages(filters = {}) {
    const params = new URLSearchParams();
    if (filters.job_id) params.append('job_id', filters.job_id);
    if (filters.worker_id) params.append('worker_id', filters.worker_id);
    if (filters.status) params.append('status', filters.status);
    const qs = params.toString();
    return this.request(`/api/wages${qs ? '?' + qs : ''}`);
  }

  getWageSummary() {
    return this.request('/api/wages/summary');
  }

  createWageRecord(payload) {
    return this.request('/api/wages', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  calculateJobWages(jobId) {
    return this.request('/api/wages/calculate', {
      method: 'POST',
      body: JSON.stringify({ job_id: jobId })
    });
  }

  approveWage(wageId, workCompleted = true, notes = '') {
    return this.request(`/api/wages/${wageId}/approve`, {
      method: 'POST',
      body: JSON.stringify({ work_completed: workCompleted, notes })
    });
  }

  getPaymentConfig() {
    return this.request('/api/payments/config');
  }

  getPayments(filters = {}) {
    const params = new URLSearchParams();
    if (filters.job_id) params.append('job_id', filters.job_id);
    if (filters.worker_id) params.append('worker_id', filters.worker_id);
    if (filters.status) params.append('status', filters.status);
    const qs = params.toString();
    return this.request(`/api/payments${qs ? '?' + qs : ''}`);
  }

  initiatePayment(wageId, paymentMethod = 'Razorpay', useGateway = true) {
    return this.request('/api/payments/initiate', {
      method: 'POST',
      body: JSON.stringify({ wage_id: wageId, payment_method: paymentMethod, use_gateway: useGateway })
    });
  }

  verifyPayment(paymentId, payload) {
    return this.request(`/api/payments/${paymentId}/verify`, {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  failPayment(paymentId, reason = '') {
    return this.request(`/api/payments/${paymentId}/fail`, {
      method: 'POST',
      body: JSON.stringify({ reason })
    });
  }

  // --- STAGE 3: RATINGS, REVIEWS & DOCUMENT VERIFICATION ---
  getReviews(filters = {}) {
    const params = new URLSearchParams();
    if (filters.target_type) params.append('target_type', filters.target_type);
    if (filters.target_id) params.append('target_id', filters.target_id);
    if (filters.job_id) params.append('job_id', filters.job_id);
    if (filters.include_hidden) params.append('include_hidden', '1');
    const qs = params.toString();
    return this.request(`/api/reviews${qs ? '?' + qs : ''}`);
  }

  submitReview(payload) {
    return this.request('/api/reviews', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  moderateReview(reviewId, action, reason = '') {
    return this.request(`/api/reviews/${reviewId}/moderate`, {
      method: 'PATCH',
      body: JSON.stringify({ action, reason })
    });
  }

  uploadVerificationDocument(formData) {
    return this.request('/api/verifications/upload', {
      method: 'POST',
      body: formData
    });
  }

  getMyVerifications() {
    return this.request('/api/verifications/mine');
  }

  getAdminVerifications(status = '', ownerType = '') {
    const params = new URLSearchParams();
    if (status) params.append('status', status);
    if (ownerType) params.append('owner_type', ownerType);
    const qs = params.toString();
    return this.request(`/api/admin/verifications${qs ? '?' + qs : ''}`);
  }

  decideVerification(docId, status, rejectionReason = '') {
    return this.request(`/api/admin/verifications/${docId}`, {
      method: 'PATCH',
      body: JSON.stringify({ status, rejection_reason: rejectionReason })
    });
  }

  getVerificationFileUrl(docId) {
    return `${this.baseUrl}/api/verifications/${docId}/file`;
  }

  // --- STAGE 4: COMPLAINTS & ADMIN MODERATION ---
  getComplaints(status = '') {
    const params = new URLSearchParams();
    if (status) params.append('status', status);
    const qs = params.toString();
    return this.request(`/api/complaints${qs ? '?' + qs : ''}`);
  }

  submitComplaint(payload) {
    return this.request('/api/complaints', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  }

  uploadComplaintEvidence(complaintId, formData) {
    return this.request(`/api/complaints/${complaintId}/evidence`, {
      method: 'POST',
      body: formData
    });
  }

  getComplaintEvidenceUrl(evidenceId) {
    return `${this.baseUrl}/api/complaints/evidence/${evidenceId}/file`;
  }

  moderateAccount(targetType, targetId, action, reason = '') {
    return this.request(`/api/admin/accounts/${encodeURIComponent(targetType)}/${encodeURIComponent(targetId)}`, {
      method: 'PATCH',
      body: JSON.stringify({ action, reason })
    });
  }

  moderateJob(jobId, action, reason = '') {
    return this.request(`/api/admin/jobs/${encodeURIComponent(jobId)}/moderate`, {
      method: 'PATCH',
      body: JSON.stringify({ action, reason })
    });
  }

  getAdminAuditLogs(filters = {}) {
    const params = new URLSearchParams();
    if (filters.limit) params.append('limit', String(filters.limit));
    if (filters.action) params.append('action', filters.action);
    if (filters.target_type) params.append('target_type', filters.target_type);
    const qs = params.toString();
    return this.request(`/api/admin/audit-logs${qs ? '?' + qs : ''}`);
  }
}

// Global instance
window.api = new ApiClient();
