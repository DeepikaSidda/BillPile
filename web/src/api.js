// Thin client for the HTTP API v2 behind the Cognito JWT authorizer.
//
// Every call attaches `Authorization: Bearer <id token>` from auth.js. The
// backend reads the caller's `user_id` only from the validated JWT `sub` claim,
// so the client never sends a user id itself (Requirement 20.1). Routes covered
// by the must-have slice: POST /uploads/presign, GET /totals, GET /bills. The
// remaining routes (settings, bill mutations, sheet download) are wired by tasks
// 13.2 and 13.3 — this module is the single extension point for them.

import { config } from './config.js';
import { getIdToken } from './auth.js';

/** Raised when an API call returns a non-2xx status. */
export class ApiError extends Error {
  constructor(status, code, message) {
    super(message || code || `HTTP ${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

/**
 * Perform an authenticated JSON request against the API.
 * @param {string} method HTTP method.
 * @param {string} path Route path beginning with "/".
 * @param {object} [options] { query, body }.
 */
async function request(method, path, { query, body } = {}) {
  const token = getIdToken();
  if (!token) {
    throw new ApiError(401, 'unauthenticated', 'no valid session; sign in first');
  }

  let url = `${config.apiUrl}${path}`;
  if (query && Object.keys(query).length > 0) {
    const params = new URLSearchParams();
    for (const [key, value] of Object.entries(query)) {
      if (value !== undefined && value !== null && value !== '') {
        params.set(key, value);
      }
    }
    const qs = params.toString();
    if (qs) url += `?${qs}`;
  }

  const headers = { Authorization: `Bearer ${token}` };
  const init = { method, headers };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }

  const res = await fetch(url, init);
  const text = await res.text();
  let payload = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = text;
    }
  }

  if (!res.ok) {
    const code = payload && typeof payload === 'object' ? payload.error : undefined;
    const message = payload && typeof payload === 'object' ? payload.message : String(payload || '');
    throw new ApiError(res.status, code, message);
  }
  return payload;
}

/**
 * Request a presigned S3 POST for a new upload.
 * @param {string} ext File extension including the dot, e.g. ".pdf".
 * @returns {Promise<{url: string, fields: Record<string,string>, key: string}>}
 */
export function presignUpload(ext) {
  return request('POST', '/uploads/presign', { body: { ext } });
}

/**
 * Upload a file to S3 using a presigned POST. The presigned `fields` must be
 * appended to the multipart form BEFORE the file part, per the S3 POST policy.
 * @param {{url: string, fields: Record<string,string>}} presigned
 * @param {File} file
 */
export async function uploadToS3(presigned, file) {
  const form = new FormData();
  for (const [key, value] of Object.entries(presigned.fields)) {
    form.append(key, value);
  }
  // The file part must be last so the policy's other fields are read first.
  form.append('file', file);

  const res = await fetch(presigned.url, { method: 'POST', body: form });
  if (!res.ok) {
    const detail = await res.text();
    throw new ApiError(res.status, 's3_upload_failed', detail || 'S3 upload rejected');
  }
}

/**
 * Fetch the Aggregate_Set for a Reporting_Period.
 * @param {string} [period="current"] "current", a "YYYY-MM" month, or "all".
 */
export function getTotals(period = 'current') {
  return request('GET', '/totals', { query: { period } });
}

/**
 * Fetch the Anomaly_Flag set for a Reporting_Period (Requirement 11.5).
 *
 * Returns `{ anomalies: [...] }` where each entry carries `flag`
 * (`missing_expected_bill` / `unusual_increase` / `suspected_duplicate`),
 * `month`, and the `category` / `biller` / `bill_id` it refers to. The page
 * already renders the anomalies embedded in the `/totals` payload (17.9); this
 * helper is the standalone route for callers that want only the anomalies.
 * @param {string} [period="current"] "current", a "YYYY-MM" month, or "all".
 */
export function getAnomalies(period = 'current') {
  return request('GET', '/anomalies', { query: { period } });
}

/**
 * List the caller's Bill_Records.
 * @param {object} [filters] { period, status }.
 */
export function getBills(filters = {}) {
  return request('GET', '/bills', { query: filters });
}

/**
 * Submit a Correction to one correctable field of a Bill_Record (Requirement 14).
 * The backend stores the Correction so it wins on every later read, recomputes the
 * Expense_Month when needed, and regenerates the sheet (PATCH /bills/{id}).
 * @param {string} billId The Bill_Record id.
 * @param {string} field One of the correctable fields (biller_name, category,
 *   currency, amount, billing_period_start/end, purchase_date, due_date,
 *   expense_month).
 * @param {string|number} value The new value. `amount` is an integer minor-unit
 *   count; date fields are ISO `YYYY-MM-DD` strings; `expense_month` is `YYYY-MM`.
 * @returns {Promise<object>} The updated Bill_Record JSON.
 */
export function correctBill(billId, field, value) {
  return request('PATCH', `/bills/${encodeURIComponent(billId)}`, {
    body: { field, value },
  });
}

/**
 * Soft-delete a Bill_Record (Requirement 15). Idempotent server-side.
 * @param {string} billId The Bill_Record id.
 * @returns {Promise<object>} The updated (deleted) Bill_Record JSON.
 */
export function deleteBill(billId) {
  return request('DELETE', `/bills/${encodeURIComponent(billId)}`);
}

/**
 * Resolve a `suspected_duplicate` Bill_Record (Requirements 6.4, 6.5).
 * @param {string} billId The Bill_Record id.
 * @param {boolean} distinct `true` confirms it as a distinct Bill (included in
 *   totals); `false` marks it a repeat (deleted).
 * @returns {Promise<object>} The updated Bill_Record JSON.
 */
export function resolveDuplicate(billId, distinct) {
  return request('POST', `/bills/${encodeURIComponent(billId)}/resolve-duplicate`, {
    body: { distinct: Boolean(distinct) },
  });
}

/**
 * Fetch the presigned GET URL for the published Consolidated_Sheet (period=all).
 * @returns {Promise<{url: string}>}
 */
export function getSheetUrl(period = 'all') {
  return request('GET', '/sheet', { query: { period } });
}

/**
 * Download the Consolidated_Sheet for a Reporting_Period (Requirement 16.2, 17.7).
 *
 * `period=all` returns a presigned S3 GET URL as `{url}` — we navigate the browser
 * to it so S3 streams the published `expenses.csv` as a download. A narrower period
 * (`YYYY-MM`) is rendered on the fly and returned as raw `text/csv`, which we wrap
 * in a Blob and save via a synthetic anchor. Either way the caller gets a file
 * download without leaving the page.
 *
 * @param {string} [period="all"] "all" or a specific "YYYY-MM" month.
 */
export async function downloadSheet(period = 'all') {
  const token = getIdToken();
  if (!token) {
    throw new ApiError(401, 'unauthenticated', 'no valid session; sign in first');
  }

  const normalized = period == null || period === '' ? 'all' : period;

  if (normalized === 'all') {
    const { url } = await getSheetUrl('all');
    if (!url) {
      throw new ApiError(502, 'no_sheet_url', 'the sheet URL was missing from the response');
    }
    triggerDownload(url, 'expenses.csv');
    return;
  }

  // A specific period is streamed back as CSV text; fetch it authenticated and
  // save a Blob so the browser writes a file rather than rendering the text.
  const res = await fetch(`${config.apiUrl}/sheet?period=${encodeURIComponent(normalized)}`, {
    method: 'GET',
    headers: { Authorization: `Bearer ${token}` },
  });
  const text = await res.text();
  if (!res.ok) {
    let code;
    let message = text;
    try {
      const parsed = JSON.parse(text);
      code = parsed.error;
      message = parsed.message;
    } catch {
      /* non-JSON error body: keep the raw text */
    }
    throw new ApiError(res.status, code, message);
  }

  const blob = new Blob([text], { type: 'text/csv' });
  const objectUrl = URL.createObjectURL(blob);
  try {
    triggerDownload(objectUrl, `expenses-${normalized}.csv`);
  } finally {
    // Revoke on the next tick so the click has been handled first.
    setTimeout(() => URL.revokeObjectURL(objectUrl), 0);
  }
}

/** Trigger a browser download of `url` via a transient anchor element. */
function triggerDownload(url, filename) {
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
}
