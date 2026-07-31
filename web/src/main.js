// Page shell for the must-have slice: auth gate, upload control, totals panel
// above the list, and the bill table.
//
// Task 13.2 added the mutation + download controls (per-row correction/delete/
// resolve-duplicate buttons and a sheet-download button).
//
// Task 13.3 adds:
//   - Live `processing` status per row (Requirement 17.8): lightweight polling
//     that refreshes bills/totals while any row is `processing` and stops once
//     none remain; cleared on sign-out.
//   - Needs-review count with a filter toggle (Requirement 17.5): the
//     needs_review_count from /totals shown next to a checkbox that filters the
//     bill table to Status needs_review client-side.
//   - Per-category delta with percentage change (Requirement 17.4): a delta
//     column in the category breakdown, joined to the subtotal rows by
//     (month, currency, category).

import {
  handleRedirectCallback,
  isAuthenticated,
  login,
  logout,
  currentUserLabel,
} from './auth.js';
import {
  presignUpload,
  uploadToS3,
  getTotals,
  getBills,
  getAnomalies,
  correctBill,
  deleteBill,
  resolveDuplicate,
  downloadSheet,
  ApiError,
} from './api.js';
import { missingConfigKeys } from './config.js';

// The Category_Domain, in the same fixed order the Categorization_Service uses
// (src/core/categorize.py). Rendered as the correction dropdown so a User can
// only pick an in-domain Category (Requirement 14.1).
const CATEGORIES = [
  'Rent',
  'Electricity',
  'Water',
  'Gas',
  'Internet',
  'Mobile',
  'Insurance',
  'Subscriptions',
  'Groceries',
  'Dining',
  'Travel',
  'Fuel',
  'Healthcare',
  'Education',
  'Other',
];

// The correctable fields the API accepts (CORRECTABLE_FIELDS in core/models.py),
// with the input hint shown for the free-text value control. `category` is
// handled separately with a dropdown.
const CORRECTABLE_FIELDS = [
  { value: 'biller_name', label: 'Biller name', hint: 'new biller name' },
  { value: 'category', label: 'Category', hint: '' },
  { value: 'currency', label: 'Currency', hint: 'e.g. USD' },
  { value: 'amount', label: 'Amount (minor units)', hint: 'integer, e.g. 1299' },
  { value: 'billing_period_start', label: 'Billing start', hint: 'YYYY-MM-DD' },
  { value: 'billing_period_end', label: 'Billing end', hint: 'YYYY-MM-DD' },
  { value: 'purchase_date', label: 'Purchase date', hint: 'YYYY-MM-DD' },
  { value: 'due_date', label: 'Due date', hint: 'YYYY-MM-DD' },
  { value: 'expense_month', label: 'Expense month', hint: 'YYYY-MM' },
];

const FIELD_HINT = Object.fromEntries(CORRECTABLE_FIELDS.map((f) => [f.value, f.hint]));

// How often to re-check the backend while any bill is still `processing`
// (Requirement 17.8). Kept coarse so a slow pipeline does not hammer the API.
const POLL_INTERVAL_MS = 5000;

// A zero-padded `YYYY-MM` month token, matching the backend's Reporting_Period
// parser (core/period.py `_MONTH_RE`, Requirement 16.1). Used for light client-
// side validation before firing a request; the API remains the source of truth
// and still returns 400 `invalid_reporting_period` for anything it rejects.
const MONTH_RE = /^\d{4}-(0[1-9]|1[0-2])$/;

const els = {};

// Client-side view state.
//   latestBills — the most recent /bills payload, so the needs-review filter can
//     re-render without another network round-trip.
//   showOnlyNeedsReview — whether the filter toggle is engaged.
//   pollTimer — the setInterval handle while any bill is `processing`, or null.
let latestBills = [];
let showOnlyNeedsReview = false;
let pollTimer = null;

// The selected Reporting_Period, expressed exactly as the API expects it
// (Requirement 16.1): a single "YYYY-MM" month, a "YYYY-MM..YYYY-MM" range,
// "all", or "" to omit the period so the API defaults to the current
// Expense_Month (Requirement 16.6). This is the single source for what the
// totals panel, deltas, anomaly list, and bill table show (Requirement 17.3).
let selectedPeriod = '';

function cacheElements() {
  els.app = document.getElementById('app');
  els.signedOut = document.getElementById('signed-out');
  els.loginBtn = document.getElementById('login-btn');
  els.logoutBtn = document.getElementById('logout-btn');
  els.signedOutLoginBtn = document.getElementById('signed-out-login-btn');
  els.userLabel = document.getElementById('user-label');
  els.fileInput = document.getElementById('file-input');
  els.uploadBtn = document.getElementById('upload-btn');
  els.uploadStatus = document.getElementById('upload-status');
  els.totalsContent = document.getElementById('totals-content');
  els.anomaliesContent = document.getElementById('anomalies-content');
  els.billsContent = document.getElementById('bills-content');
  els.billsStatus = document.getElementById('bills-status');
  els.needsReviewCount = document.getElementById('needs-review-count');
  els.reviewFilter = document.getElementById('review-filter');
  els.periodMode = document.getElementById('period-mode');
  els.periodMonth = document.getElementById('period-month');
  els.periodRange = document.getElementById('period-range');
  els.periodStart = document.getElementById('period-start');
  els.periodEnd = document.getElementById('period-end');
  els.periodApply = document.getElementById('period-apply');
  els.periodStatus = document.getElementById('period-status');
  els.downloadPeriod = document.getElementById('download-period');
  els.downloadBtn = document.getElementById('download-btn');
  els.downloadStatus = document.getElementById('download-status');
}

// ---------------------------------------------------------------------------
// Formatting helpers
// ---------------------------------------------------------------------------

// Minor-unit exponents for the currencies that are not the 2-decimal default.
// The API returns every amount as an integer count of minor units (Req 9.1);
// the front end only needs enough of the table to render what a household uses.
const MINOR_EXPONENT = { JPY: 0, KWD: 3, BHD: 3, OMR: 3 };

/** Render an integer minor-unit amount as a fixed-point string for its currency. */
function formatAmount(amountMinor, currency) {
  const exponent = MINOR_EXPONENT[currency] ?? 2;
  const negative = amountMinor < 0;
  const digits = Math.abs(amountMinor).toString().padStart(exponent + 1, '0');
  let text;
  if (exponent === 0) {
    text = digits;
  } else {
    const whole = digits.slice(0, -exponent);
    const frac = digits.slice(-exponent);
    text = `${whole}.${frac}`;
  }
  return `${negative ? '-' : ''}${text} ${currency}`;
}

/** Escape text for safe insertion into innerHTML. */
function esc(value) {
  const span = document.createElement('span');
  span.textContent = value == null ? '' : String(value);
  return span.innerHTML;
}

/**
 * Render a Category_Delta percentage (Requirement 10.6 / 17.4) as it arrives in
 * the /totals payload: a number becomes a signed one-decimal percent, the
 * literal `"new"` (a category that had no spend in the preceding month) passes
 * through, and `null` (both sides zero) renders as blank.
 */
function formatPct(pct) {
  if (pct === 'new') return 'new';
  if (pct === null || pct === undefined) return '';
  const n = Number(pct);
  if (!Number.isFinite(n)) return '';
  const sign = n > 0 ? '+' : '';
  return `${sign}${n.toFixed(1)}%`;
}

/**
 * Render one category breakdown delta cell: the absolute change as a currency
 * amount plus the percentage change in parentheses. A missing delta (no matching
 * (month, currency, category) entry) renders as an em dash.
 */
function formatDeltaCell(delta, currency) {
  if (!delta) return '<span class="hint">—</span>';
  const amount = formatAmount(delta.delta_minor, currency);
  const pctText = formatPct(delta.pct);
  const sign = delta.delta_minor > 0 ? 'up' : delta.delta_minor < 0 ? 'down' : 'flat';
  const text = pctText ? `${amount} (${pctText})` : amount;
  return `<span class="delta delta-${sign}">${esc(text)}</span>`;
}

// ---------------------------------------------------------------------------
// Upload control (Requirement 17.1)
// ---------------------------------------------------------------------------

function extensionOf(file) {
  const name = file.name || '';
  const dot = name.lastIndexOf('.');
  return dot >= 0 ? name.slice(dot).toLowerCase() : '';
}

async function onUpload() {
  const file = els.fileInput.files && els.fileInput.files[0];
  if (!file) {
    setUploadStatus('Choose a file first.', 'warn');
    return;
  }
  const ext = extensionOf(file);
  if (!ext) {
    setUploadStatus('That file has no recognizable extension.', 'warn');
    return;
  }

  els.uploadBtn.disabled = true;
  try {
    setUploadStatus('Requesting upload URL…', 'busy');
    const presigned = await presignUpload(ext);

    setUploadStatus('Uploading…', 'busy');
    await uploadToS3(presigned, file);

    setUploadStatus('Uploaded. Processing will start shortly.', 'ok');
    els.fileInput.value = '';

    // Refresh totals and the list so the new (processing) bill appears once the
    // pipeline registers it. A manual refresh is enough for the must-have slice;
    // live status polling is task 13.3.
    await refreshData();
  } catch (err) {
    setUploadStatus(uploadErrorMessage(err), 'error');
  } finally {
    els.uploadBtn.disabled = false;
  }
}

function uploadErrorMessage(err) {
  if (err instanceof ApiError) {
    if (err.code === 'unsupported_media_type') {
      return 'That file type is not supported. Use JPEG, PNG, HEIC, or PDF.';
    }
    return `Upload failed: ${err.message}`;
  }
  return `Upload failed: ${err.message || err}`;
}

function setUploadStatus(message, kind) {
  els.uploadStatus.textContent = message;
  els.uploadStatus.dataset.kind = kind || '';
}

// ---------------------------------------------------------------------------
// Totals panel (Requirement 17.2) — rendered ABOVE the bill list
// ---------------------------------------------------------------------------

function renderTotals(totals) {
  const monthTotals = totals.month_totals || [];
  const subtotals = totals.category_subtotals || [];
  const deltas = totals.category_deltas || [];

  if (monthTotals.length === 0 && subtotals.length === 0) {
    els.totalsContent.innerHTML = '<p class="hint">No spending recorded for this period yet.</p>';
    return;
  }

  const monthRows = monthTotals
    .map(
      (t) =>
        `<li><span class="label">${esc(t.month)}</span><span class="value">${esc(
          formatAmount(t.amount, t.currency),
        )}</span></li>`,
    )
    .join('');

  // Index the Category_Deltas by (month, currency, category) so each subtotal
  // row can pick up its month-over-month change (Requirement 17.4).
  const deltaByKey = new Map();
  for (const d of deltas) {
    deltaByKey.set(`${d.month}\u0000${d.currency}\u0000${d.category}`, d);
  }

  // Category_Subtotal breakdown with the per-category delta + percentage column.
  const catRows = subtotals
    .map((s) => {
      const delta = deltaByKey.get(`${s.month}\u0000${s.currency}\u0000${s.category}`);
      return `<tr><td>${esc(s.month)}</td><td>${esc(s.category)}</td><td class="num">${esc(
        formatAmount(s.amount, s.currency),
      )}</td><td class="num">${formatDeltaCell(delta, s.currency)}</td></tr>`;
    })
    .join('');

  els.totalsContent.innerHTML = `
    <div class="month-totals">
      <h3>Month total</h3>
      <ul class="total-list">${monthRows || '<li class="hint">—</li>'}</ul>
    </div>
    <div class="category-breakdown">
      <h3>By category</h3>
      <table class="breakdown-table">
        <thead><tr><th>Month</th><th>Category</th><th class="num">Amount</th><th class="num">Change</th></tr></thead>
        <tbody>${catRows || '<tr><td colspan="4" class="hint">—</td></tr>'}</tbody>
      </table>
    </div>
  `;
}

// Human-readable label per Anomaly_Flag (Requirement 17.9). The set matches the
// Anomaly_Flag domain in core/aggregate.py.
const ANOMALY_LABEL = {
  missing_expected_bill: 'Missing expected bill',
  unusual_increase: 'Unusual increase',
  suspected_duplicate: 'Suspected duplicate',
};

/**
 * Describe what a single anomaly refers to (Requirement 17.9): its category,
 * biller, and/or bill, plus any extra `detail` string the Aggregation_Engine
 * attached. Returns a plain string; the caller escapes it.
 */
function anomalyReference(a) {
  const parts = [];
  if (a.category) parts.push(a.category);
  if (a.biller) parts.push(a.biller);
  if (a.bill_id) parts.push(`bill ${a.bill_id}`);
  let text = parts.join(' · ');
  if (a.detail) text = text ? `${text} — ${a.detail}` : a.detail;
  return text;
}

/**
 * Render every Anomaly_Flag of the selected Reporting_Period as a list
 * (Requirement 17.9), read from the `anomalies` array embedded in the /totals
 * payload. Each row shows the flag label, the month it applies to, and the
 * category/biller/bill it refers to. An empty set renders nothing.
 */
function renderAnomalies(anomalies) {
  if (!els.anomaliesContent) return;
  const list = anomalies || [];
  if (list.length === 0) {
    els.anomaliesContent.innerHTML = '';
    return;
  }

  const items = list
    .map((a) => {
      const label = ANOMALY_LABEL[a.flag] || a.flag;
      const reference = anomalyReference(a);
      const month = a.month ? `<span class="anomaly-month">${esc(a.month)}</span>` : '';
      const refHtml = reference
        ? `<span class="anomaly-ref">${esc(reference)}</span>`
        : '';
      return `<li class="anomaly anomaly-${esc(a.flag)}">
        <span class="anomaly-flag">${esc(label)}</span>
        ${month}${refHtml}
      </li>`;
    })
    .join('');

  els.anomaliesContent.innerHTML = `
    <h3>Anomalies</h3>
    <ul class="anomaly-list">${items}</ul>
  `;
}

/**
 * Show the needs-review count from /totals prominently next to the filter
 * toggle (Requirement 17.5).
 */
function renderNeedsReviewCount(count) {
  const n = Number(count) || 0;
  if (!els.needsReviewCount) return;
  els.needsReviewCount.textContent = n === 1 ? '1 needs review' : `${n} need review`;
  els.needsReviewCount.dataset.pending = n > 0 ? 'yes' : 'no';
}

// ---------------------------------------------------------------------------
// Bill table (Requirement 17.2)
// ---------------------------------------------------------------------------

function renderBills(bills) {
  latestBills = bills || [];

  if (latestBills.length === 0) {
    els.billsContent.innerHTML = '<p class="hint">No bills yet. Upload one above to get started.</p>';
    return;
  }

  // Needs-review filter (Requirement 17.5): when engaged, show only the
  // Bill_Records whose Status is needs_review.
  const visible = showOnlyNeedsReview
    ? latestBills.filter((b) => b.status === 'needs_review')
    : latestBills;

  if (visible.length === 0) {
    els.billsContent.innerHTML =
      '<p class="hint">No bills need review right now.</p>';
    return;
  }

  const rows = visible.map((b) => renderBillRow(b)).join('');

  els.billsContent.innerHTML = `
    <table class="bills-table">
      <thead>
        <tr>
          <th>Biller</th><th>Category</th><th>Currency</th>
          <th class="num">Amount</th><th>Status</th><th>Month</th>
          <th>Actions</th>
        </tr>
      </thead>
      <tbody>${rows}</tbody>
    </table>
  `;
}

/** Render one bill row including the mutation controls (Requirement 17.6). */
function renderBillRow(b) {
  return `
    <tr data-bill-id="${esc(b.bill_id)}">
      <td>${esc(b.biller_name || '—')}</td>
      <td>${esc(b.category || '—')}</td>
      <td>${esc(b.currency || '')}</td>
      <td class="num">${esc(
        b.amount_minor != null ? formatAmount(b.amount_minor, b.currency) : '—',
      )}</td>
      <td><span class="status status-${esc(b.status)}">${esc(b.status)}</span></td>
      <td>${esc(b.expense_month || '—')}</td>
      <td class="actions">${renderRowActions(b)}</td>
    </tr>`;
}

/** Build the per-row correction form, delete button, and resolve controls. */
function renderRowActions(b) {
  const fieldOptions = CORRECTABLE_FIELDS.map(
    (f) => `<option value="${esc(f.value)}">${esc(f.label)}</option>`,
  ).join('');

  const categoryOptions = CATEGORIES.map(
    (c) => `<option value="${esc(c)}">${esc(c)}</option>`,
  ).join('');

  // The first field is biller_name, so the free-text value control shows and the
  // category dropdown starts hidden. onFieldChange keeps them in sync.
  const correction = `
    <div class="correction">
      <select class="corr-field" aria-label="Field to correct">${fieldOptions}</select>
      <input class="corr-value" type="text" placeholder="${esc(FIELD_HINT.biller_name)}"
             aria-label="Corrected value" />
      <select class="corr-category" aria-label="New category" hidden>${categoryOptions}</select>
      <button type="button" data-action="apply-correction">Apply</button>
    </div>`;

  const del = `<button type="button" class="danger" data-action="delete">Delete</button>`;

  // Resolve controls only apply to suspected duplicates (Requirements 6.4, 6.5).
  const resolve =
    b.status === 'suspected_duplicate'
      ? `<div class="resolve">
           <button type="button" data-action="resolve-distinct">Distinct</button>
           <button type="button" class="danger" data-action="resolve-repeat">Repeat</button>
         </div>`
      : '';

  return `${correction}${del}${resolve}`;
}

// ---------------------------------------------------------------------------
// Data loading
// ---------------------------------------------------------------------------

/**
 * Reload totals and bills. `quiet` skips the "Loading…" placeholders so the
 * background processing poll (Requirement 17.8) refreshes in place without the
 * table flashing.
 */
async function refreshData(quiet = false) {
  await Promise.all([loadTotals(quiet), loadBills(quiet), loadAnomalies(quiet)]);
}

/**
 * Friendly text for a load failure. A rejected Reporting_Period surfaces the
 * same guidance regardless of which panel hit it (Requirement 16.3 → 17.3);
 * anything else falls back to the raw message.
 */
function loadErrorText(what, err) {
  if (err instanceof ApiError && err.code === 'invalid_reporting_period') {
    return 'That reporting period is not valid. Use a month as YYYY-MM, a YYYY-MM..YYYY-MM range, or all.';
  }
  return `Could not load ${what}: ${err.message || err}`;
}

async function loadTotals(quiet = false) {
  if (!quiet) els.totalsContent.innerHTML = '<p class="hint">Loading totals…</p>';
  try {
    // "" omits the period so the API defaults to the current Expense_Month
    // (Requirement 16.6); otherwise the selected month/range/all is sent (16.1).
    const totals = await getTotals(selectedPeriod);
    renderTotals(totals);
    renderNeedsReviewCount(totals.needs_review_count || 0);
  } catch (err) {
    if (!quiet) {
      els.totalsContent.innerHTML = `<p class="error">${esc(loadErrorText('totals', err))}</p>`;
    }
  }
}

async function loadBills(quiet = false) {
  if (!quiet) els.billsContent.innerHTML = '<p class="hint">Loading bills…</p>';
  try {
    // The bill list is restricted to the same Reporting_Period as the totals so
    // the panels stay in lockstep (Requirement 17.3).
    const result = await getBills({ period: selectedPeriod });
    const bills = result.bills || [];
    renderBills(bills);
    // Start or stop the live-status poll based on what came back.
    updateProcessingPoll(bills);
  } catch (err) {
    if (!quiet) {
      els.billsContent.innerHTML = `<p class="error">${esc(loadErrorText('bills', err))}</p>`;
    }
  }
}

/**
 * Load every Anomaly_Flag of the selected Reporting_Period (Requirement 17.9),
 * restricted to the same period as the totals and bill list (Requirement 17.3).
 */
async function loadAnomalies(quiet = false) {
  if (!els.anomaliesContent) return;
  try {
    const result = await getAnomalies(selectedPeriod);
    renderAnomalies(result.anomalies || []);
  } catch (err) {
    if (!quiet) {
      els.anomaliesContent.innerHTML = `<p class="error">${esc(loadErrorText('anomalies', err))}</p>`;
    }
  }
}

// ---------------------------------------------------------------------------
// Live processing status (Requirement 17.8)
// ---------------------------------------------------------------------------

/**
 * Keep a lightweight poll running while any bill is still `processing` so its
 * Status updates without a manual reload, and stop the poll once none remain.
 */
function updateProcessingPoll(bills) {
  const anyProcessing = (bills || []).some((b) => b.status === 'processing');
  if (anyProcessing && pollTimer === null) {
    pollTimer = setInterval(pollTick, POLL_INTERVAL_MS);
  } else if (!anyProcessing && pollTimer !== null) {
    stopProcessingPoll();
  }
}

/** Stop the processing poll if it is running. */
function stopProcessingPoll() {
  if (pollTimer !== null) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

/** One background refresh tick; quiet so the table refreshes in place. */
function pollTick() {
  refreshData(true);
}

/** Re-render the bill table from cached data when the filter toggle changes. */
function onReviewFilterChange() {
  showOnlyNeedsReview = Boolean(els.reviewFilter && els.reviewFilter.checked);
  renderBills(latestBills);
}

// ---------------------------------------------------------------------------
// Reporting_Period selector (Requirement 17.3)
// ---------------------------------------------------------------------------

/** The client's current calendar month as `YYYY-MM`, used as the download default. */
function currentClientMonth() {
  const now = new Date();
  const year = now.getFullYear();
  const month = String(now.getMonth() + 1).padStart(2, '0');
  return `${year}-${month}`;
}

/** Set the small status line under the period control. */
function setPeriodStatus(message, kind) {
  if (!els.periodStatus) return;
  els.periodStatus.textContent = message || '';
  els.periodStatus.dataset.kind = kind || '';
}

/**
 * Resolve the current control state into an API period string plus the value to
 * seed the download control with (Requirement 17.3, 17.7). Returns `{ok:false,
 * message}` when the YYYY-MM inputs fail light client-side validation so the
 * caller can surface a friendly hint without firing a request.
 *
 *   current → ""   (omit; API defaults to the current Expense_Month, 16.6)
 *   month   → "YYYY-MM"
 *   range   → "YYYY-MM..YYYY-MM"
 *   all     → "all"
 *
 * The download control cannot express "current" (the sheet route has no such
 * value), so for that mode it is seeded with the client's current month.
 */
function resolveSelectedPeriod() {
  const mode = els.periodMode.value;
  if (mode === 'all') {
    return { ok: true, period: 'all', download: 'all' };
  }
  if (mode === 'month') {
    const month = els.periodMonth.value.trim();
    if (!MONTH_RE.test(month)) {
      return { ok: false, message: 'Enter the month as YYYY-MM.' };
    }
    return { ok: true, period: month, download: month };
  }
  if (mode === 'range') {
    const start = els.periodStart.value.trim();
    const end = els.periodEnd.value.trim();
    if (!MONTH_RE.test(start) || !MONTH_RE.test(end)) {
      return { ok: false, message: 'Enter both months as YYYY-MM.' };
    }
    if (start > end) {
      return { ok: false, message: 'The start month must not be after the end month.' };
    }
    const range = `${start}..${end}`;
    return { ok: true, period: range, download: range };
  }
  // Current month: omit the period and let the download default to this month.
  return { ok: true, period: '', download: currentClientMonth() };
}

/**
 * Read the control, and if the selection is valid, make it the single source for
 * every panel: refresh totals, deltas, the anomaly list, and the bill list, and
 * seed the download control's period to match (Requirement 17.3, 17.7).
 */
function applyPeriod() {
  const resolved = resolveSelectedPeriod();
  if (!resolved.ok) {
    setPeriodStatus(resolved.message, 'warn');
    return;
  }
  setPeriodStatus('', '');
  selectedPeriod = resolved.period;
  if (els.downloadPeriod) els.downloadPeriod.value = resolved.download;
  refreshData();
}

/**
 * Show the inputs that belong to the chosen mode. The zero-input modes (current
 * / all) apply immediately; the YYYY-MM modes wait for the user to confirm via
 * Apply or by committing an input so a half-typed month is not sent.
 */
function onPeriodModeChange() {
  const mode = els.periodMode.value;
  els.periodMonth.hidden = mode !== 'month';
  els.periodRange.hidden = mode !== 'range';
  els.periodApply.hidden = mode === 'current' || mode === 'all';
  setPeriodStatus('', '');
  if (mode === 'current' || mode === 'all') {
    applyPeriod();
  }
}

/** Apply on Enter so a keyboard user does not have to reach for the button. */
function onPeriodInputKeydown(event) {
  if (event.key === 'Enter') {
    event.preventDefault();
    applyPeriod();
  }
}

// ---------------------------------------------------------------------------
// Mutation controls (Requirement 17.6): correction, delete, resolve-duplicate
// ---------------------------------------------------------------------------

/** Show a transient status message under the bills panel controls. */
function setBillsStatus(message, kind) {
  els.billsStatus.textContent = message || '';
  els.billsStatus.dataset.kind = kind || '';
}

/** Toggle the free-text value input vs. the category dropdown for a row. */
function onFieldChange(fieldSelect) {
  const row = fieldSelect.closest('tr');
  if (!row) return;
  const valueInput = row.querySelector('.corr-value');
  const categorySelect = row.querySelector('.corr-category');
  const field = fieldSelect.value;
  if (field === 'category') {
    valueInput.hidden = true;
    categorySelect.hidden = false;
  } else {
    categorySelect.hidden = true;
    valueInput.hidden = false;
    valueInput.placeholder = FIELD_HINT[field] || 'new value';
  }
}

/** Read the correction {field, value} for a row, coercing amount to an integer. */
function readCorrection(row) {
  const field = row.querySelector('.corr-field').value;
  let value;
  if (field === 'category') {
    value = row.querySelector('.corr-category').value;
  } else {
    value = row.querySelector('.corr-value').value.trim();
  }
  if (field === 'amount') {
    const n = Number(value);
    if (Number.isFinite(n)) value = Math.trunc(n);
  }
  return { field, value };
}

/** Delegated click handler for the per-row mutation buttons. */
async function onBillsClick(event) {
  const button = event.target.closest('button[data-action]');
  if (!button || !els.billsContent.contains(button)) return;

  const row = button.closest('tr[data-bill-id]');
  if (!row) return;
  const billId = row.dataset.billId;
  const action = button.dataset.action;

  // Disable every control in the row while the mutation is in flight.
  const rowControls = row.querySelectorAll('button, select, input');
  rowControls.forEach((el) => (el.disabled = true));
  setBillsStatus('Saving…', 'busy');

  try {
    if (action === 'apply-correction') {
      const { field, value } = readCorrection(row);
      if (value === '' || value == null) {
        setBillsStatus('Enter a value to correct.', 'warn');
        return;
      }
      await correctBill(billId, field, value);
      setBillsStatus('Correction saved.', 'ok');
    } else if (action === 'delete') {
      await deleteBill(billId);
      setBillsStatus('Bill deleted.', 'ok');
    } else if (action === 'resolve-distinct') {
      await resolveDuplicate(billId, true);
      setBillsStatus('Marked as a distinct bill.', 'ok');
    } else if (action === 'resolve-repeat') {
      await resolveDuplicate(billId, false);
      setBillsStatus('Marked as a repeat and removed.', 'ok');
    } else {
      return;
    }
    // Refresh the list and totals so the row/totals reflect the change.
    await refreshData();
  } catch (err) {
    setBillsStatus(mutationErrorMessage(err), 'error');
    // Re-enable this row's controls; a full refresh did not run on error.
    rowControls.forEach((el) => (el.disabled = false));
  }
}

function mutationErrorMessage(err) {
  if (err instanceof ApiError) {
    if (err.code === 'invalid_correction_value') {
      return `That value was rejected: ${err.message}`;
    }
    if (err.code === 'invalid_correction_field') {
      return 'That field cannot be corrected.';
    }
    if (err.code === 'invalid_status_transition') {
      return 'That bill is not a suspected duplicate anymore.';
    }
    if (err.status === 404) {
      return 'That bill no longer exists.';
    }
    return `Action failed: ${err.message}`;
  }
  return `Action failed: ${err.message || err}`;
}

/** Delegated change handler that keeps the value control in sync with the field. */
function onBillsChange(event) {
  const fieldSelect = event.target.closest('.corr-field');
  if (fieldSelect) onFieldChange(fieldSelect);
}

// ---------------------------------------------------------------------------
// Download control (Requirement 17.7)
// ---------------------------------------------------------------------------

async function onDownload() {
  const period = (els.downloadPeriod.value || 'all').trim() || 'all';
  els.downloadBtn.disabled = true;
  setDownloadStatus('Preparing download…', 'busy');
  try {
    await downloadSheet(period);
    setDownloadStatus('Download started.', 'ok');
  } catch (err) {
    setDownloadStatus(downloadErrorMessage(err), 'error');
  } finally {
    els.downloadBtn.disabled = false;
  }
}

function downloadErrorMessage(err) {
  if (err instanceof ApiError) {
    if (err.code === 'invalid_reporting_period') {
      return 'Enter "all" or a month as YYYY-MM.';
    }
    return `Download failed: ${err.message}`;
  }
  return `Download failed: ${err.message || err}`;
}

function setDownloadStatus(message, kind) {
  els.downloadStatus.textContent = message || '';
  els.downloadStatus.dataset.kind = kind || '';
}

// ---------------------------------------------------------------------------
// Auth gate + bootstrap
// ---------------------------------------------------------------------------

function showSignedIn() {
  els.app.hidden = false;
  els.signedOut.hidden = true;
  els.logoutBtn.hidden = false;
  els.loginBtn.hidden = true;
  const label = currentUserLabel();
  if (label) {
    els.userLabel.hidden = false;
    els.userLabel.textContent = label;
  }
}

function showSignedOut() {
  // No session, so no bills to poll for (Requirement 17.8 cleanup).
  stopProcessingPoll();
  els.app.hidden = true;
  els.signedOut.hidden = false;
  els.logoutBtn.hidden = true;
  els.loginBtn.hidden = false;
  els.userLabel.hidden = true;
}

/** Stop the live-status poll before handing off to the hosted-UI sign-out. */
function onLogout() {
  stopProcessingPoll();
  logout();
}

function showConfigError(missing) {
  els.signedOut.hidden = false;
  els.app.hidden = true;
  els.signedOut.innerHTML = `
    <p class="error">The app is not configured. Missing: ${esc(missing.join(', '))}.</p>
    <p class="hint">Set the VITE_ environment variables and rebuild.</p>
  `;
}

function wireEvents() {
  els.uploadBtn.addEventListener('click', onUpload);
  els.loginBtn.addEventListener('click', login);
  els.logoutBtn.addEventListener('click', onLogout);
  els.signedOutLoginBtn.addEventListener('click', login);

  // Needs-review filter toggle (Requirement 17.5): re-render from cached bills.
  els.reviewFilter.addEventListener('change', onReviewFilterChange);

  // Reporting_Period selector (Requirement 17.3): the mode toggles which inputs
  // show and drives every panel + the download default.
  els.periodMode.addEventListener('change', onPeriodModeChange);
  els.periodApply.addEventListener('click', applyPeriod);
  for (const input of [els.periodMonth, els.periodStart, els.periodEnd]) {
    input.addEventListener('change', applyPeriod);
    input.addEventListener('keydown', onPeriodInputKeydown);
  }

  // Mutation controls are delegated because the bill rows are re-rendered on
  // every refresh (task 13.2 — Requirement 17.6).
  els.billsContent.addEventListener('click', onBillsClick);
  els.billsContent.addEventListener('change', onBillsChange);

  // Download control (Requirement 17.7).
  els.downloadBtn.addEventListener('click', onDownload);
}

function init() {
  cacheElements();
  wireEvents();

  // Seed the download control to match the initial selector state (Current
  // month) so the two agree before the user touches anything (Requirement 17.7).
  const initial = resolveSelectedPeriod();
  if (initial.ok && els.downloadPeriod) els.downloadPeriod.value = initial.download;

  const missing = missingConfigKeys();
  if (missing.length > 0) {
    showConfigError(missing);
    return;
  }

  // Capture tokens if this load is the hosted-UI redirect callback.
  handleRedirectCallback();

  if (isAuthenticated()) {
    showSignedIn();
    refreshData();
  } else {
    showSignedOut();
  }
}

document.addEventListener('DOMContentLoaded', init);
