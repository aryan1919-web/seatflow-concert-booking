/* SeatFlow Frontend Application — Vanilla JS */
(() => {
  "use strict";

  const STORAGE_KEYS = {
    customerToken: "seatflow_customer_token",
    sessionLabel: "seatflow_session_label",
    presetTokens: "seatflow_preset_tokens",
  };

  const MAX_SELECT = 8;
  const POLL_INTERVAL_MS = 5000;

  const state = {
    customerToken: "",
    sessionLabel: "Customer A",
    seats: [],
    sections: [],
    seatsPerRow: 16,
    event: null,
    summary: { total: 0, available: 0, held: 0, held_by_me: 0, sold: 0 },
    holdTtlSeconds: 120,
    serverOffsetMs: 0, // server_time - Date.now()
    selectedIds: new Set(),
    activeHold: null, // { hold_token, held_until, seats, total_amount, ... }
    bookings: [],
    analytics: null,
    activities: [],
    lastConfirmedBooking: null,
    currentTicketBooking: null,
    pendingIdempotencyKey: null,
    pollTimer: null,
    countdownTimer: null,
  };

  // -------------------- Utilities --------------------
  function makeUuid(prefix = "cust") {
    const rand =
      typeof crypto !== "undefined" && crypto.randomUUID
        ? crypto.randomUUID().replace(/-/g, "").slice(0, 12)
        : Math.random().toString(36).slice(2, 14);
    return `${prefix}-${rand}`;
  }

  function formatINR(amount) {
    return "₹" + Number(amount || 0).toLocaleString("en-IN");
  }

  function formatCountdown(ms) {
    const clamped = Math.max(0, Math.ceil(ms / 1000));
    const mins = String(Math.floor(clamped / 60)).padStart(2, "0");
    const secs = String(clamped % 60).padStart(2, "0");
    return `${mins}:${secs}`;
  }

  function formatDateUtc(isoString) {
    if (!isoString) return "—";
    try {
      const d = new Date(isoString);
      return d.toLocaleString("en-IN", {
        dateStyle: "medium",
        timeStyle: "short",
      });
    } catch {
      return isoString;
    }
  }

  function serverNowMs() {
    return Date.now() + state.serverOffsetMs;
  }

  function syncServerClock(serverIso) {
    if (!serverIso) return;
    const parsed = Date.parse(serverIso);
    if (!Number.isNaN(parsed)) {
      state.serverOffsetMs = parsed - Date.now();
    }
  }

  function showToast(message, type = "info") {
    const container = document.getElementById("toast-container");
    if (!container) return;
    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.textContent = message;
    container.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.25s ease";
      setTimeout(() => el.remove(), 260);
    }, 3800);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  // -------------------- Customer Session --------------------
  function getPresetTokens() {
    try {
      const raw = localStorage.getItem(STORAGE_KEYS.presetTokens);
      if (raw) return JSON.parse(raw);
    } catch {
      // ignore storage errors
    }
    const defaults = {
      A: makeUuid("custA"),
      B: makeUuid("custB"),
    };
    try {
      localStorage.setItem(STORAGE_KEYS.presetTokens, JSON.stringify(defaults));
    } catch {
      // ignore
    }
    return defaults;
  }

  function initSession() {
    const presets = getPresetTokens();
    let token = localStorage.getItem(STORAGE_KEYS.customerToken);
    let label = localStorage.getItem(STORAGE_KEYS.sessionLabel);

    if (!token) {
      token = presets.A;
      label = "Customer A";
      localStorage.setItem(STORAGE_KEYS.customerToken, token);
      localStorage.setItem(STORAGE_KEYS.sessionLabel, label);
    }
    state.customerToken = token;
    state.sessionLabel = label || "Customer";
    renderSessionIndicators();
  }

  function switchSession(token, label) {
    state.customerToken = token;
    state.sessionLabel = label;
    state.selectedIds.clear();
    state.activeHold = null;
    state.pendingIdempotencyKey = null;
    localStorage.setItem(STORAGE_KEYS.customerToken, token);
    localStorage.setItem(STORAGE_KEYS.sessionLabel, label);
    renderSessionIndicators();
    showToast(`Switched session to ${label}`, "info");
    refreshAll(true);
  }

  function renderSessionIndicators() {
    const shortId = state.customerToken.slice(-6);
    const pillText = document.getElementById("nav-session-label");
    if (pillText) pillText.textContent = `${state.sessionLabel} • ${shortId}`;

    const accName = document.getElementById("account-session-name");
    if (accName) accName.textContent = state.sessionLabel;

    const accTok = document.getElementById("account-customer-token");
    if (accTok) accTok.textContent = state.customerToken;
  }

  // -------------------- API Client --------------------
  async function apiFetch(url, options = {}) {
    const headers = Object.assign(
      {
        "Content-Type": "application/json",
        "X-Customer-Token": state.customerToken,
      },
      options.headers || {}
    );
    const resp = await fetch(url, Object.assign({}, options, { headers }));
    let data = {};
    try {
      data = await resp.json();
    } catch {
      data = {};
    }
    if (data.server_time) syncServerClock(data.server_time);
    return { ok: resp.ok, status: resp.status, data };
  }

  // -------------------- Navigation --------------------
  function switchView(viewName) {
    document.querySelectorAll(".view").forEach((el) => {
      el.classList.toggle("active", el.id === `view-${viewName}`);
    });
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === viewName);
    });
    if (viewName === "bookings") {
      loadBookings();
    }
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  // -------------------- Data Loading --------------------
  async function loadSeats(silent = false) {
    const syncEl = document.getElementById("sync-status");
    const res = await apiFetch(`/api/seats?customer_token=${encodeURIComponent(state.customerToken)}`);
    if (!res.ok) {
      if (!silent) showToast(res.data.error || "Failed to load seat map.", "error");
      if (syncEl) syncEl.textContent = "Sync error";
      return;
    }

    state.event = res.data.event;
    state.sections = res.data.sections || [];
    state.seatsPerRow = res.data.seats_per_row || 16;
    state.seats = res.data.seats || [];
    state.summary = res.data.summary || state.summary;
    state.holdTtlSeconds = res.data.hold_ttl_seconds || 120;

    // Drop any draft-selected seats that are no longer available
    const seatById = new Map(state.seats.map((s) => [s.id, s]));
    for (const sid of Array.from(state.selectedIds)) {
      const seat = seatById.get(sid);
      if (!seat || seat.status !== "AVAILABLE") {
        state.selectedIds.delete(sid);
      }
    }

    if (res.data.event) {
      applyEventMetadata(res.data.event);
    }

    if (syncEl) {
      const t = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      syncEl.innerHTML = `<span class="sync-dot"></span> Live • ${t}`;
    }

    renderStats();
    renderSeatMap();
    renderSummary();
  }

  function applyEventMetadata(ev) {
    if (!ev) return;
    state.event = ev;
    const setText = (id, val) => {
      const el = document.getElementById(id);
      if (el && val !== undefined && val !== null) el.textContent = val;
    };
    setText("hero-event-name", ev.name);
    setText("hero-event-desc", ev.description);
    setText("hero-venue", ev.venue);
    setText("hero-date", ev.date);
    setText("hero-time", ev.time);
    setText("modal-event-subtitle", `${ev.name} • ${ev.venue} • ${ev.date}`);
    setText("art-ticket-sub", `${ev.venue.toUpperCase()} • ${(ev.short_date || ev.date).toUpperCase()}`);
    if (state.sections.length) {
      const vip = state.sections.find((s) => s.section === "VIP") || state.sections[0];
      if (vip) setText("art-ticket-vip", formatINR(vip.price));
    }
    const mins = Math.floor(state.holdTtlSeconds / 60);
    const secs = state.holdTtlSeconds % 60;
    setText("art-ticket-hold", `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")} MIN`);
  }

  async function loadAnalytics(silent = false) {
    const res = await apiFetch("/api/analytics");
    if (!res.ok) {
      if (!silent) showToast(res.data.error || "Failed to load live analytics.", "error");
      return;
    }
    state.analytics = res.data;
    renderAnalytics();
  }

  async function loadActivity(silent = false) {
    const res = await apiFetch("/api/activity?limit=15");
    if (!res.ok) {
      if (!silent) showToast(res.data.error || "Failed to load activity feed.", "error");
      return;
    }
    state.activities = res.data.activities || [];
    renderActivity();
  }

  async function loadCurrentHold(silent = false) {
    const res = await apiFetch(`/api/holds/current?customer_token=${encodeURIComponent(state.customerToken)}`);
    if (!res.ok) {
      if (!silent) showToast(res.data.error || "Could not verify active hold.", "error");
      return;
    }
    const previousHold = state.activeHold;
    state.activeHold = res.data.hold || null;

    if (previousHold && !state.activeHold && !silent) {
      showToast("Your seat hold has expired and seats are back on sale.", "warning");
      closeModal();
    }

    if (state.activeHold) {
      state.selectedIds.clear();
    }

    renderSeatMap();
    renderSummary();
    updateCountdownUI();
  }

  async function loadBookings(silent = false) {
    const res = await apiFetch(`/api/bookings?customer_token=${encodeURIComponent(state.customerToken)}`);
    if (!res.ok) {
      if (!silent) showToast(res.data.error || "Failed to load bookings.", "error");
      return;
    }
    if (res.data.event) {
      applyEventMetadata(res.data.event);
    }
    state.bookings = res.data.bookings || [];
    renderBookings();
  }

  async function refreshAll(silent = true) {
    await Promise.all([
      loadSeats(silent),
      loadCurrentHold(silent),
      loadBookings(silent),
      loadAnalytics(silent),
      loadActivity(silent),
    ]);
  }

  // -------------------- Rendering --------------------
  function renderStats() {
    document.getElementById("stat-available").textContent = state.summary.available ?? 0;
    document.getElementById("stat-held").textContent = state.summary.held ?? 0;
    document.getElementById("stat-sold").textContent = state.summary.sold ?? 0;
  }

  function renderAnalytics() {
    const a = state.analytics;
    if (!a) return;

    const total = Number(a.total_seats || 0);
    const available = Number(a.available_seats || 0);
    const held = Number(a.held_seats || 0);
    const sold = Number(a.sold_seats || 0);
    const occPct = Number(a.occupancy_pct || 0);
    const heldPct = Number(a.held_pct || 0);
    const availPct = Math.max(0, 100 - occPct - heldPct);

    document.getElementById("kpi-total-seats").textContent = total;
    document.getElementById("kpi-available-seats").textContent = available;
    document.getElementById("kpi-held-seats").textContent = held;
    document.getElementById("kpi-sold-seats").textContent = sold;
    document.getElementById("kpi-occupancy-pct").textContent = `${occPct.toFixed(1)}%`;
    document.getElementById("kpi-revenue").textContent = formatINR(a.total_revenue || 0);
    document.getElementById("kpi-bookings-count").textContent =
      `${a.confirmed_bookings_count || 0} confirmed booking(s)`;
    document.getElementById("analytics-occupancy-pill").textContent = `${occPct.toFixed(1)}% Occupied`;

    document.getElementById("occ-bar-sold").style.width = `${occPct}%`;
    document.getElementById("occ-bar-held").style.width = `${heldPct}%`;
    document.getElementById("occ-bar-available").style.width = `${availPct}%`;

    const sectionsWrap = document.getElementById("analytics-sections");
    if (sectionsWrap && Array.isArray(a.sections)) {
      sectionsWrap.innerHTML = a.sections
        .map(
          (sec) => `
          <div class="sec-metric">
            <strong>${escapeHtml(sec.section)}</strong>
            <span>${sec.sold}/${sec.total} sold • ${sec.held} held</span>
            <span>Revenue: ${formatINR(sec.revenue)}</span>
          </div>
        `
        )
        .join("");
    }
  }

  function formatActivityLabel(eventType) {
    const map = {
      HOLD_CREATED: "Hold Created",
      HOLD_CANCELLED: "Hold Cancelled",
      HOLD_EXPIRED: "Hold Expired",
      PAYMENT_DEMO_COMPLETED: "Demo Payment",
      BOOKING_CONFIRMED: "Booking Confirmed",
      CHECKOUT_EXPIRED_REJECTED: "Late Checkout Blocked",
    };
    return map[eventType] || eventType;
  }

  function renderActivity() {
    const listEl = document.getElementById("activity-feed-list");
    if (!listEl) return;

    if (!state.activities.length) {
      listEl.innerHTML = `<div class="activity-empty">No booking activity recorded yet.</div>`;
      return;
    }

    listEl.innerHTML = state.activities
      .map(
        (item) => `
        <div class="activity-item">
          <div class="activity-item-top">
            <span class="activity-badge badge-${escapeHtml(item.event_type)}">${escapeHtml(formatActivityLabel(item.event_type))}</span>
            <span class="activity-time">${escapeHtml(formatDateUtc(item.created_at))}</span>
          </div>
          <div class="activity-message">${escapeHtml(item.message)}</div>
          <div class="activity-meta">
            Actor: ${escapeHtml(item.customer_label || "System")}${item.reference_token ? ` • Ref: ${escapeHtml(item.reference_token)}` : ""}
          </div>
        </div>
      `
      )
      .join("");
  }

  function renderSeatMap() {
    const container = document.getElementById("seatmap-grid");
    if (!container) return;

    if (!state.seats.length) {
      container.innerHTML = `<div class="loading-state">No seats found in database.</div>`;
      return;
    }

    const seatsBySection = new Map();
    for (const s of state.seats) {
      if (!seatsBySection.has(s.section)) seatsBySection.set(s.section, []);
      seatsBySection.get(s.section).push(s);
    }

    const aisleAfter = Math.floor(state.seatsPerRow / 2);

    const html = state.sections
      .map((sec) => {
        const sectionSeats = seatsBySection.get(sec.section) || [];
        const rowsMap = new Map();
        for (const s of sectionSeats) {
          if (!rowsMap.has(s.row_label)) rowsMap.set(s.row_label, []);
          rowsMap.get(s.row_label).push(s);
        }

        const rowsHtml = sec.rows
          .map((rowLabel) => {
            const rowSeats = (rowsMap.get(rowLabel) || []).sort((a, b) => a.seat_number - b.seat_number);
            const buttons = rowSeats
              .map((seat, idx) => {
                let cls = "seat-available";
                let statusText = "Available";
                let disabled = false;

                if (seat.status === "SOLD") {
                  cls = "seat-sold";
                  statusText = "Sold";
                  disabled = true;
                } else if (seat.status === "HELD" && seat.owned_by_me) {
                  cls = "seat-held-me";
                  statusText = "Held by you";
                } else if (seat.status === "HELD") {
                  cls = "seat-held-other";
                  statusText = "Held by another customer";
                } else if (state.selectedIds.has(seat.id)) {
                  cls = "seat-selected";
                  statusText = "Selected";
                }

                const gap = idx + 1 === aisleAfter ? `<span class="aisle-gap" aria-hidden="true"></span>` : "";
                return `<button
                  type="button"
                  class="seat-btn ${cls}"
                  data-seat-id="${seat.id}"
                  data-status="${seat.status}"
                  data-owned="${seat.owned_by_me ? "1" : "0"}"
                  aria-label="Seat ${seat.label} — ${seat.section} — ${formatINR(seat.price)} — ${statusText}"
                  title="${seat.label} (${seat.section}) • ${formatINR(seat.price)} • ${statusText}"
                  ${disabled ? "disabled" : ""}
                >${seat.seat_number}</button>${gap}`;
              })
              .join("");

            return `
              <div class="seat-row">
                <span class="row-label">${escapeHtml(rowLabel)}</span>
                <div class="row-seats">${buttons}</div>
                <span class="row-label">${escapeHtml(rowLabel)}</span>
              </div>
            `;
          })
          .join("");

        return `
          <div class="section-block section-${sec.section.toLowerCase()}">
            <div class="section-header">
              <div class="section-title-group">
                <span class="section-badge">${escapeHtml(sec.section)}</span>
                <span class="section-desc">${escapeHtml(sec.description)}</span>
              </div>
              <span class="section-price">${formatINR(sec.price)} / seat</span>
            </div>
            ${rowsHtml}
          </div>
        `;
      })
      .join("");

    container.innerHTML = html;

    container.querySelectorAll(".seat-btn").forEach((btn) => {
      btn.addEventListener("click", () => handleSeatClick(btn));
    });
  }

  function handleSeatClick(btn) {
    const seatId = Number(btn.dataset.seatId);
    const status = btn.dataset.status;
    const owned = btn.dataset.owned === "1";

    if (status === "SOLD") {
      showToast("This seat is already sold.", "error");
      return;
    }

    if (status === "HELD" && !owned) {
      showToast("This seat is currently held by another customer.", "warning");
      return;
    }

    if (state.activeHold) {
      if (owned) {
        showToast("These seats are already held for you. Continue to payment or cancel your hold.", "info");
      } else {
        showToast("You already have an active hold. Complete payment or cancel it first.", "warning");
      }
      return;
    }

    if (state.selectedIds.has(seatId)) {
      state.selectedIds.delete(seatId);
    } else {
      if (state.selectedIds.size >= MAX_SELECT) {
        showToast(`You can select at most ${MAX_SELECT} seats per hold.`, "warning");
        return;
      }
      state.selectedIds.add(seatId);
    }
    renderSeatMap();
    renderSummary();
  }

  function renderSummary() {
    const titleEl = document.getElementById("summary-title");
    const subtitleEl = document.getElementById("summary-subtitle");
    const countEl = document.getElementById("selected-count");
    const qtyEl = document.getElementById("summary-qty");
    const totalEl = document.getElementById("summary-total");
    const listEl = document.getElementById("summary-seats-list");
    const holdBanner = document.getElementById("hold-banner");
    const draftActions = document.getElementById("draft-actions");
    const holdActions = document.getElementById("hold-actions");
    const holdBtn = document.getElementById("btn-hold-seats");
    const clearBtn = document.getElementById("btn-clear-selection");

    if (state.activeHold) {
      const heldSeats = state.activeHold.seats || [];
      titleEl.textContent = "Your Held Seats";
      subtitleEl.textContent = "Reserved exclusively for you until timer expires";
      countEl.textContent = heldSeats.length;
      qtyEl.textContent = heldSeats.length;
      totalEl.textContent = formatINR(state.activeHold.total_amount);

      holdBanner.classList.remove("hidden");
      document.getElementById("hold-token-preview").textContent = state.activeHold.hold_token.slice(-10);

      draftActions.classList.add("hidden");
      holdActions.classList.remove("hidden");

      listEl.innerHTML = heldSeats
        .map(
          (s) => `
          <div class="summary-seat-item">
            <div class="summary-seat-left">
              <span class="seat-pill-label">${escapeHtml(s.label)}</span>
              <div class="summary-seat-meta">
                <strong>${escapeHtml(s.section)}</strong>
                <small>Row ${escapeHtml(s.row_label)} • Seat ${s.seat_number}</small>
              </div>
            </div>
            <div class="summary-seat-right">
              <span>${formatINR(s.price)}</span>
            </div>
          </div>
        `
        )
        .join("");
      return;
    }

    // Draft selection mode
    holdBanner.classList.add("hidden");
    draftActions.classList.remove("hidden");
    holdActions.classList.add("hidden");
    titleEl.textContent = "Booking Summary";
    subtitleEl.textContent = `Pick up to ${MAX_SELECT} available seats`;

    const selectedSeats = state.seats
      .filter((s) => state.selectedIds.has(s.id))
      .sort((a, b) => a.row_label.localeCompare(b.row_label) || a.seat_number - b.seat_number);

    const total = selectedSeats.reduce((sum, s) => sum + Number(s.price), 0);
    countEl.textContent = selectedSeats.length;
    qtyEl.textContent = selectedSeats.length;
    totalEl.textContent = formatINR(total);
    holdBtn.disabled = selectedSeats.length === 0;
    clearBtn.disabled = selectedSeats.length === 0;

    if (!selectedSeats.length) {
      listEl.innerHTML = `
        <div class="empty-summary">
          <div class="empty-icon" aria-hidden="true">🎟️</div>
          <p>No seats selected yet.</p>
          <span>Click any green seat on the map to begin your booking.</span>
        </div>
      `;
      return;
    }

    listEl.innerHTML = selectedSeats
      .map(
        (s) => `
        <div class="summary-seat-item">
          <div class="summary-seat-left">
            <span class="seat-pill-label">${escapeHtml(s.label)}</span>
            <div class="summary-seat-meta">
              <strong>${escapeHtml(s.section)}</strong>
              <small>Row ${escapeHtml(s.row_label)} • Seat ${s.seat_number}</small>
            </div>
          </div>
          <div class="summary-seat-right">
            <span>${formatINR(s.price)}</span>
            <button class="remove-seat-btn" type="button" data-remove-id="${s.id}" title="Remove ${escapeHtml(s.label)}">×</button>
          </div>
        </div>
      `
      )
      .join("");

    listEl.querySelectorAll(".remove-seat-btn").forEach((b) => {
      b.addEventListener("click", () => {
        state.selectedIds.delete(Number(b.dataset.removeId));
        renderSeatMap();
        renderSummary();
      });
    });
  }

  function renderBookings() {
    const badge = document.getElementById("nav-bookings-count");
    if (badge) {
      badge.textContent = state.bookings.length;
      badge.classList.toggle("hidden", state.bookings.length === 0);
    }

    const listEl = document.getElementById("bookings-list");
    if (!listEl) return;

    if (!state.bookings.length) {
      listEl.innerHTML = `
        <div class="card empty-card">
          <div class="empty-icon" aria-hidden="true">🎫</div>
          <h3>No bookings yet for ${escapeHtml(state.sessionLabel)}</h3>
          <p class="subtitle">Once you hold seats and complete the demo checkout, your tickets will appear here.</p>
        </div>
      `;
      return;
    }

    const ev = state.event || {
      name: "The Grand Music Festival 2026",
      venue: "Ahmedabad Arena",
      date: "Loading…",
      time: "",
    };

    listEl.innerHTML = state.bookings
      .map(
        (b, idx) => `
        <div class="booking-card">
          <div>
            <div class="booking-top-line">
              <span class="booking-ref">${escapeHtml(b.booking_reference)}</span>
              <span class="pill pill-success">${escapeHtml(b.status)} • DEMO</span>
            </div>
            <div class="booking-concert-line">
              ${escapeHtml(ev.name)} • ${escapeHtml(ev.venue)}
            </div>
            <div class="booking-meta-line">
              Concert: <strong>${escapeHtml(ev.date)}${ev.time ? ` • ${escapeHtml(ev.time)}` : ""}</strong>
              <br />
              Booked on: ${escapeHtml(formatDateUtc(b.created_at))}
            </div>
            <div class="booking-seat-chips">
              ${(b.seats || [])
                .map(
                  (s) =>
                    `<span class="seat-chip-tag">${escapeHtml(s.label)} (${escapeHtml(s.section)} • ${formatINR(s.price)})</span>`
                )
                .join("")}
            </div>
            <div class="booking-card-actions">
              <button class="btn btn-secondary btn-sm btn-open-ticket" type="button" data-booking-idx="${idx}">
                🎫 View Digital Ticket
              </button>
            </div>
          </div>
          <div class="booking-amount-col">
            <small>Total Paid (Demo)</small>
            <strong>${formatINR(b.amount)}</strong>
          </div>
        </div>
      `
      )
      .join("");

    listEl.querySelectorAll(".btn-open-ticket").forEach((btn) => {
      btn.addEventListener("click", () => {
        const booking = state.bookings[Number(btn.dataset.bookingIdx)];
        if (booking) openTicketModal(booking);
      });
    });
  }

  // -------------------- Digital Ticket & Demo QR --------------------
  function generateDemoQrSvg(seedText, size = 148) {
    // Deterministic 21x21 pseudo-QR SVG with standard 7x7 finder corners.
    // Explicitly a visual DEMO representation — NOT a real scannable admission credential.
    const cells = 21;
    let hash = 2166136261;
    for (let i = 0; i < seedText.length; i++) {
      hash ^= seedText.charCodeAt(i);
      hash = Math.imul(hash, 16777619);
    }

    const nextBit = () => {
      hash ^= hash << 13;
      hash ^= hash >>> 17;
      hash ^= hash << 5;
      return (hash >>> 0) & 1;
    };

    const isFinder = (r, c) =>
      (r < 7 && c < 7) || (r < 7 && c >= cells - 7) || (r >= cells - 7 && c < 7);

    const drawFinder = (r0, c0) => {
      const parts = [];
      parts.push(`<rect x="${c0}" y="${r0}" width="7" height="7" fill="#0f172a"/>`);
      parts.push(`<rect x="${c0 + 1}" y="${r0 + 1}" width="5" height="5" fill="#ffffff"/>`);
      parts.push(`<rect x="${c0 + 2}" y="${r0 + 2}" width="3" height="3" fill="#0f172a"/>`);
      return parts.join("");
    };

    const rects = [
      `<rect x="0" y="0" width="${cells}" height="${cells}" fill="#ffffff"/>`,
      drawFinder(0, 0),
      drawFinder(0, cells - 7),
      drawFinder(cells - 7, 0),
    ];

    for (let r = 0; r < cells; r++) {
      for (let c = 0; c < cells; c++) {
        if (isFinder(r, c)) continue;
        // Keep 1-cell quiet zone around finder patterns
        const nearTopLeft = r < 8 && c < 8;
        const nearTopRight = r < 8 && c >= cells - 8;
        const nearBottomLeft = r >= cells - 8 && c < 8;
        if (nearTopLeft || nearTopRight || nearBottomLeft) continue;

        if (r === 6 || c === 6) {
          if ((r + c) % 2 === 0) {
            rects.push(`<rect x="${c}" y="${r}" width="1" height="1" fill="#0f172a"/>`);
          }
          continue;
        }
        if (nextBit() === 1) {
          rects.push(`<rect x="${c}" y="${r}" width="1" height="1" fill="#0f172a"/>`);
        }
      }
    }

    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="-1 -1 ${cells + 2} ${cells + 2}" width="${size}" height="${size}" role="img" aria-label="Demo QR representation">${rects.join("")}</svg>`;
  }

  function openTicketModal(booking) {
    if (!booking) return;
    state.currentTicketBooking = booking;
    const ev = state.event || {
      id: "grand-music-fest-2026",
      name: "The Grand Music Festival 2026",
      venue: "Ahmedabad Arena",
      date: "Saturday, 26 December 2026",
      time: "6:30 PM IST (Gates open 5:00 PM)",
    };

    document.getElementById("ticket-modal-title").textContent = ev.name;
    document.getElementById("ticket-venue").textContent = ev.venue;
    document.getElementById("ticket-event-date").textContent = ev.date;
    document.getElementById("ticket-event-time").textContent = ev.time;
    document.getElementById("ticket-ref").textContent = booking.booking_reference;
    document.getElementById("ticket-stub-ref").textContent = booking.booking_reference;
    document.getElementById("ticket-booked-on").textContent = formatDateUtc(booking.created_at);
    document.getElementById("ticket-status-pill").textContent = `${booking.status} • DEMO`;
    document.getElementById("ticket-total-amount").textContent = formatINR(booking.amount);

    const seatsHtml = (booking.seats || [])
      .map(
        (s) => `
        <div class="ticket-seat-row">
          <span><strong>Seat ${escapeHtml(s.label)}</strong> • ${escapeHtml(s.section)} (Row ${escapeHtml(s.row_label)})</span>
          <strong>${formatINR(s.price)}</strong>
        </div>
      `
      )
      .join("");
    document.getElementById("ticket-seats-list").innerHTML = seatsHtml;

    const qrSeed = `DEMO|${ev.id}|${booking.booking_reference}|${(booking.seat_labels || []).join(",")}`;
    document.getElementById("ticket-qr-container").innerHTML = generateDemoQrSvg(qrSeed, 150);

    document.getElementById("ticket-modal").classList.remove("hidden");
  }

  function closeTicketModal() {
    const modal = document.getElementById("ticket-modal");
    if (modal) modal.classList.add("hidden");
  }

  function downloadDigitalTicket() {
    const booking = state.currentTicketBooking;
    if (!booking) return;
    const ev = state.event || {
      id: "grand-music-fest-2026",
      name: "The Grand Music Festival 2026",
      venue: "Ahmedabad Arena",
      date: "Saturday, 26 December 2026",
      time: "6:30 PM IST",
    };
    const qrSeed = `DEMO|${ev.id}|${booking.booking_reference}|${(booking.seat_labels || []).join(",")}`;
    const qrSvg = generateDemoQrSvg(qrSeed, 160);
    const seatRows = (booking.seats || [])
      .map(
        (s) =>
          `<tr><td style="padding:8px;border-bottom:1px solid #e2e8f0"><strong>${escapeHtml(s.label)}</strong></td><td style="padding:8px;border-bottom:1px solid #e2e8f0">${escapeHtml(s.section)}</td><td style="padding:8px;border-bottom:1px solid #e2e8f0;text-align:right">${formatINR(s.price)}</td></tr>`
      )
      .join("");

    const docHtml = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<title>SeatFlow Demo Ticket — ${escapeHtml(booking.booking_reference)}</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #f6f7fb; padding: 32px; color: #0f172a; }
  .ticket { max-width: 720px; margin: 0 auto; background: #fff; border: 2px solid #c7d2fe; border-radius: 16px; overflow: hidden; }
  .ribbon { background: #1e1b4b; color: #fef3c7; text-align: center; font-size: 12px; font-weight: 800; letter-spacing: 0.08em; padding: 10px; }
  .grid { display: flex; flex-wrap: wrap; }
  .main { flex: 1 1 420px; padding: 24px; }
  .stub { width: 220px; border-left: 2px dashed #cbd5e1; background: #f8faff; padding: 20px; text-align: center; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; }
  .meta { background: #f1f3f9; border-radius: 10px; padding: 12px; margin: 14px 0; font-size: 13px; line-height: 1.6; }
  table { width: 100%; border-collapse: collapse; font-size: 14px; }
  .total { display: flex; justify-content: space-between; font-weight: 800; margin-top: 12px; font-size: 15px; }
  small { color: #64748b; }
</style>
</head>
<body>
  <div class="ticket">
    <div class="ribbon">DEMO DIGITAL TICKET — NOT A REAL ADMISSION CREDENTIAL</div>
    <div class="grid">
      <div class="main">
        <div style="color:#5b46f6;font-weight:900;font-size:16px">SeatFlow</div>
        <h1 style="margin:6px 0 4px;font-size:22px">${escapeHtml(ev.name)}</h1>
        <div style="color:#475569;font-weight:600">${escapeHtml(ev.venue)}</div>
        <div class="meta">
          <strong>Concert Date:</strong> ${escapeHtml(ev.date)}<br/>
          <strong>Showtime:</strong> ${escapeHtml(ev.time)}<br/>
          <strong>Booking Reference:</strong> <code>${escapeHtml(booking.booking_reference)}</code><br/>
          <strong>Booked on:</strong> ${escapeHtml(formatDateUtc(booking.created_at))}<br/>
          <strong>Status:</strong> ${escapeHtml(booking.status)} (DEMO)
        </div>
        <table>${seatRows}</table>
        <div class="total"><span>Total Paid (Demo)</span><span>${formatINR(booking.amount)}</span></div>
      </div>
      <div class="stub">
        ${qrSvg}
        <strong>Demo QR Code</strong>
        <small>Simulated representation only. Not valid for real venue entry.</small>
        <code>${escapeHtml(booking.booking_reference)}</code>
      </div>
    </div>
  </div>
</body>
</html>`;

    const blob = new Blob([docHtml], { type: "text/html;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `SeatFlow-Demo-Ticket-${booking.booking_reference}.html`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast(`Downloaded demo ticket ${booking.booking_reference}`, "success");
  }

  // -------------------- Countdown --------------------
  function updateCountdownUI() {
    const hold = state.activeHold;
    if (!hold) return;

    const expiryMs = Date.parse(hold.held_until);
    const remainingMs = expiryMs - serverNowMs();
    const formatted = formatCountdown(remainingMs);
    const pct = Math.max(0, Math.min(100, (remainingMs / (state.holdTtlSeconds * 1000)) * 100));

    const timerEl = document.getElementById("hold-countdown");
    const barEl = document.getElementById("hold-progress-bar");
    const bannerEl = document.getElementById("hold-banner");
    const modalTimerEl = document.getElementById("modal-countdown");

    if (timerEl) timerEl.textContent = formatted;
    if (modalTimerEl) modalTimerEl.textContent = formatted;
    if (barEl) barEl.style.width = `${pct}%`;
    if (bannerEl) bannerEl.classList.toggle("urgent", remainingMs <= 30000);

    if (remainingMs <= 0) {
      // Authoritative refresh from backend to release seats
      state.activeHold = null;
      showToast("Hold timer ended. Syncing released seats with server…", "warning");
      closeModal();
      refreshAll(true);
    }
  }

  // -------------------- Booking Actions --------------------
  async function handleHoldSeats() {
    const seatIds = Array.from(state.selectedIds);
    if (!seatIds.length) return;

    const btn = document.getElementById("btn-hold-seats");
    btn.disabled = true;
    btn.textContent = "Holding seats…";

    try {
      const res = await apiFetch("/api/holds", {
        method: "POST",
        body: JSON.stringify({
          seat_ids: seatIds,
          customer_token: state.customerToken,
        }),
      });

      if (!res.ok) {
        showToast(res.data.error || "Unable to hold selected seats.", "error");
        await refreshAll(true);
        return;
      }

      state.activeHold = {
        hold_token: res.data.hold_token,
        held_until: res.data.held_until,
        seats: res.data.seats,
        seat_labels: res.data.seat_labels,
        total_amount: res.data.total_amount,
      };
      state.selectedIds.clear();
      state.pendingIdempotencyKey = makeUuid("idem");
      showToast(
        `Held ${(res.data.seat_labels || []).join(", ")} for ${Math.round((res.data.ttl_seconds || 120) / 60)} minutes!`,
        "success"
      );
      await loadSeats(true);
      await Promise.all([loadAnalytics(true), loadActivity(true)]);
      updateCountdownUI();
    } finally {
      btn.textContent = "Hold Selected Seats";
      btn.disabled = state.selectedIds.size === 0;
    }
  }

  async function handleCancelHold() {
    if (!state.activeHold) return;
    const btn = document.getElementById("btn-cancel-hold");
    btn.disabled = true;
    try {
      const res = await apiFetch("/api/holds/cancel", {
        method: "POST",
        body: JSON.stringify({
          customer_token: state.customerToken,
          hold_token: state.activeHold.hold_token,
        }),
      });
      if (!res.ok) {
        showToast(res.data.error || "Could not cancel hold.", "error");
      } else {
        showToast("Hold cancelled. Seats are back on sale.", "info");
      }
      state.activeHold = null;
      state.pendingIdempotencyKey = null;
      await refreshAll(true);
    } finally {
      btn.disabled = false;
    }
  }

  // -------------------- Payment Modal --------------------
  function openPaymentModal() {
    if (!state.activeHold) {
      showToast("Hold seats first before continuing to payment.", "warning");
      return;
    }
    if (!state.pendingIdempotencyKey) {
      state.pendingIdempotencyKey = makeUuid("idem");
    }

    const modal = document.getElementById("payment-modal");
    document.getElementById("modal-step-pay").classList.remove("hidden");
    document.getElementById("modal-step-success").classList.add("hidden");
    document.getElementById("modal-error").classList.add("hidden");
    document.getElementById("idempotent-result-box").classList.add("hidden");

    const seats = state.activeHold.seats || [];
    document.getElementById("modal-seat-labels").textContent = seats.map((s) => s.label).join(", ");
    document.getElementById("modal-total-amount").textContent = formatINR(state.activeHold.total_amount);
    document.getElementById("modal-idem-key").textContent = state.pendingIdempotencyKey;
    document.getElementById("modal-seat-breakdown").innerHTML = seats
      .map(
        (s) =>
          `<div class="breakdown-line"><span>${escapeHtml(s.label)} — ${escapeHtml(s.section)}</span><span>${formatINR(s.price)}</span></div>`
      )
      .join("");

    modal.classList.remove("hidden");
    updateCountdownUI();
  }

  function closeModal() {
    const modal = document.getElementById("payment-modal");
    if (modal) modal.classList.add("hidden");
  }

  async function executeCheckout(isDuplicateTest = false) {
    const holdToken = isDuplicateTest
      ? state.lastConfirmedBooking?.hold_token
      : state.activeHold?.hold_token;
    const idemKey = isDuplicateTest
      ? state.lastConfirmedBooking?.idempotency_key
      : state.pendingIdempotencyKey;

    if (!holdToken || !idemKey) return;

    const btn = document.getElementById(isDuplicateTest ? "btn-test-duplicate" : "btn-confirm-payment");
    const errBox = document.getElementById("modal-error");
    btn.disabled = true;
    errBox.classList.add("hidden");

    try {
      const res = await apiFetch("/api/checkout", {
        method: "POST",
        headers: { "Idempotency-Key": idemKey },
        body: JSON.stringify({
          hold_token: holdToken,
          customer_token: state.customerToken,
          idempotency_key: idemKey,
        }),
      });

      if (!res.ok) {
        errBox.textContent = `${res.data.error || "Checkout failed."} (HTTP ${res.status})`;
        errBox.classList.remove("hidden");
        if (res.status === 410 || res.status === 404) {
          await refreshAll(true);
        }
        return;
      }

      const booking = res.data.booking;
      state.lastConfirmedBooking = booking;

      if (isDuplicateTest) {
        const resultBox = document.getElementById("idempotent-result-box");
        resultBox.textContent = `HTTP ${res.status} — Duplicate prevented! idempotent_replay=${res.data.idempotent_replay}. Returned exact same booking ${booking.booking_reference} (no double charge or duplicate row).`;
        resultBox.classList.remove("hidden");
        showToast("Duplicate checkout safely replayed!", "success");
        return;
      }

      // First confirmation
      state.activeHold = null;
      state.pendingIdempotencyKey = null;

      document.getElementById("modal-step-pay").classList.add("hidden");
      document.getElementById("modal-step-success").classList.remove("hidden");
      document.getElementById("confirm-ref").textContent = booking.booking_reference;
      document.getElementById("confirm-seats").textContent = (booking.seat_labels || []).join(", ");
      document.getElementById("confirm-amount").textContent = formatINR(booking.amount);
      document.getElementById("confirm-status").textContent = `${booking.status} (DEMO)`;
      document.getElementById("confirm-event-date").textContent = state.event
        ? `${state.event.date} • ${state.event.time}`
        : "—";
      document.getElementById("confirm-date").textContent = formatDateUtc(booking.created_at);
      document.getElementById("confirm-message").textContent = res.data.message || "Your seats are confirmed!";

      showToast(`Booking ${booking.booking_reference} confirmed!`, "success");
      await refreshAll(true);
    } finally {
      btn.disabled = false;
    }
  }

  // -------------------- Event Bindings --------------------
  function bindEvents() {
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    document.querySelectorAll("[data-view-link]").forEach((link) => {
      link.addEventListener("click", (e) => {
        e.preventDefault();
        switchView(link.dataset.viewLink);
      });
    });

    document.getElementById("session-pill").addEventListener("click", () => switchView("account"));
    document.getElementById("btn-scroll-seats").addEventListener("click", () => {
      document.getElementById("seating-workspace").scrollIntoView({ behavior: "smooth" });
    });
    document.getElementById("btn-hero-bookings").addEventListener("click", () => switchView("bookings"));
    document.getElementById("btn-bookings-to-events").addEventListener("click", () => switchView("events"));

    document.getElementById("btn-refresh-seats").addEventListener("click", () => {
      refreshAll(false);
    });
    document.getElementById("btn-refresh-bookings").addEventListener("click", () => {
      loadBookings(false);
    });
    document.getElementById("btn-refresh-activity").addEventListener("click", () => {
      Promise.all([loadAnalytics(false), loadActivity(false)]);
    });

    document.getElementById("btn-clear-selection").addEventListener("click", () => {
      state.selectedIds.clear();
      renderSeatMap();
      renderSummary();
    });
    document.getElementById("btn-hold-seats").addEventListener("click", handleHoldSeats);
    document.getElementById("btn-cancel-hold").addEventListener("click", handleCancelHold);
    document.getElementById("btn-open-payment").addEventListener("click", openPaymentModal);

    // Modal controls
    document.getElementById("btn-close-modal").addEventListener("click", closeModal);
    document.getElementById("btn-cancel-modal").addEventListener("click", closeModal);
    document.getElementById("btn-confirm-payment").addEventListener("click", () => executeCheckout(false));
    document.getElementById("btn-test-duplicate").addEventListener("click", () => executeCheckout(true));
    document.getElementById("btn-view-ticket").addEventListener("click", () => {
      if (state.lastConfirmedBooking) {
        closeModal();
        openTicketModal(state.lastConfirmedBooking);
      }
    });
    document.getElementById("btn-success-done").addEventListener("click", closeModal);
    document.getElementById("btn-success-bookings").addEventListener("click", () => {
      closeModal();
      switchView("bookings");
    });

    document.getElementById("payment-modal").addEventListener("click", (e) => {
      if (e.target.id === "payment-modal") closeModal();
    });

    // Ticket modal controls
    document.getElementById("btn-close-ticket-modal").addEventListener("click", closeTicketModal);
    document.getElementById("btn-ticket-done").addEventListener("click", closeTicketModal);
    document.getElementById("btn-print-ticket").addEventListener("click", () => window.print());
    document.getElementById("btn-download-ticket").addEventListener("click", downloadDigitalTicket);
    document.getElementById("ticket-modal").addEventListener("click", (e) => {
      if (e.target.id === "ticket-modal") closeTicketModal();
    });

    // Account controls
    document.getElementById("btn-copy-token").addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(state.customerToken);
        showToast("Customer token copied to clipboard.", "success");
      } catch {
        showToast("Copy failed — select the token manually.", "warning");
      }
    });

    document.getElementById("btn-switch-a").addEventListener("click", () => {
      const presets = getPresetTokens();
      switchSession(presets.A, "Customer A");
    });
    document.getElementById("btn-switch-b").addEventListener("click", () => {
      const presets = getPresetTokens();
      switchSession(presets.B, "Customer B");
    });
    document.getElementById("btn-new-session").addEventListener("click", () => {
      const num = Math.floor(Math.random() * 90 + 10);
      switchSession(makeUuid(`cust${num}`), `Guest ${num}`);
    });

    document.getElementById("btn-check-health").addEventListener("click", async () => {
      const el = document.getElementById("health-status-text");
      el.textContent = "Checking…";
      const res = await apiFetch("/api/health");
      if (res.ok) {
        el.textContent = `OK • ${res.data.total_seats} seats • Hold TTL ${res.data.hold_ttl_seconds}s • DB: ${res.data.database}`;
      } else {
        el.textContent = `Error (HTTP ${res.status})`;
      }
    });
  }

  // -------------------- Bootstrap --------------------
  async function init() {
    initSession();
    bindEvents();
    await refreshAll(true);

    state.pollTimer = setInterval(() => {
      if (document.hidden) return;
      loadSeats(true);
      loadCurrentHold(true);
      loadAnalytics(true);
      loadActivity(true);
    }, POLL_INTERVAL_MS);

    state.countdownTimer = setInterval(updateCountdownUI, 500);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
