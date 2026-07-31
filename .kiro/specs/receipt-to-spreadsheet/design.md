# Design Document

## Overview

A household member uploads every bill and receipt for the month. The system reads each one, files it under exactly one expense month with a category, and regenerates a single consolidated CSV holding every bill with per-category subtotals, monthly totals, and a grand total per currency. A short prose summary and a monthly close-out email sit on top of numbers the system computed itself.

The design is a serverless, event-driven pipeline on AWS. Its shape is driven by three forces from the requirements:

1. **All numbers come from code, never from a model.** Amazon Bedrock assigns a category (a label from a closed domain) and writes prose. Every monetary value is computed by the Aggregation_Engine in integer minor units (Requirements 9, 12; Assumption 9).
2. **The aggregation and sheet-generation logic must be pure.** Requirements 8, 9, 10, and 11 demand deterministic, order-independent, byte-identical output. That logic lives in a `core` package that imports no AWS SDK and touches no I/O, so 15 of the 20 correctness properties can be tested as property-based tests over in-memory data in milliseconds.
3. **Recompute, do not patch.** At most 300 uploads per user per month (Requirement 21.1, Assumption 10) means a full recompute of a user's totals on every change is cheap and eliminates the entire class of drift bugs that incremental total updates invite. Requirements 14.6 and 15.2 are then satisfied structurally rather than by hand-written deltas.

Scope discipline: this is a weekend-scoped build. The must-have path is **upload → analyze → one sheet with monthly totals and a grand total**. Everything marked **[Optional]** in requirements.md (XLSX workbook 7.9, mid-month progress note 18.7) is kept off the critical path and is not implemented in the first pass.

## Architecture

### Pipeline

```mermaid
flowchart TB
    subgraph Client
        WA["Web_App<br/>static site, CloudFront + S3"]
    end

    subgraph Auth
        COG["Cognito User Pool<br/>JWT"]
    end

    subgraph API["API_Service — API Gateway HTTP API + Lambda"]
        APIL["api_handler<br/>presign, list, correct,<br/>delete, totals, download"]
    end

    subgraph Storage
        S3U[("S3 bucket<br/>uploads/{user_id}/")]
        S3S[("S3 bucket<br/>sheets/{user_id}/expenses.csv<br/>summary-YYYY-MM.txt")]
        DDB[("DynamoDB<br/>single table")]
    end

    subgraph Pipeline["Processing pipeline"]
        ING["Ingestion_Service<br/>ingest_handler"]
        EXT["Extraction_Service<br/>extract_handler"]
        CAT["Categorization_Service<br/>+ Month_Assigner<br/>+ duplicate check"]
        AGG["Aggregation_Engine<br/>+ Sheet_Generator<br/>+ Summary_Writer<br/>publish_handler"]
    end

    subgraph AI["Managed AI"]
        TXT["Amazon Textract<br/>AnalyzeExpense"]
        BR["Amazon Bedrock<br/>Nova Lite"]
    end

    subgraph Sched["Scheduled close-out"]
        EB["EventBridge Scheduler<br/>hourly cron"]
        NOT["Notification_Service<br/>closeout_handler"]
        SES["Amazon SES"]
    end

    WA -->|"1. POST /uploads/presign<br/>Bearer JWT"| APIL
    APIL --> COG
    WA -->|"2. presigned PUT ≤15 min"| S3U
    S3U -->|"3. ObjectCreated → SQS"| ING
    ING -->|"4. hash, quota, media type"| DDB
    ING -->|"5. SQS"| EXT
    EXT -->|"6. AnalyzeExpense"| TXT
    EXT -->|"7. Extracted_Fields"| DDB
    EXT -->|"8. SQS"| CAT
    CAT -->|"9. category JSON"| BR
    CAT -->|"10. category, month, dup key"| DDB
    CAT -->|"11. SQS fan-in per user"| AGG
    AGG -->|"12. read all Bill_Records"| DDB
    AGG -->|"13. prose over Aggregate_Set"| BR
    AGG -->|"14. temp key then atomic replace"| S3S
    WA -->|"15. GET /sheet → presigned GET"| APIL
    APIL --> S3S

    EB --> NOT
    NOT --> DDB
    NOT --> SES
    SES -->|"Monthly_Close_Out"| WA
```

### Why event chaining over Step Functions

Each stage is triggered by an SQS queue, and each queue has its own Lambda with its own reserved concurrency, redrive policy, and DLQ. Step Functions Express would also work, but SQS gives exactly what Requirement 19 asks for — three attempts with exponential backoff from 2 seconds, then a DLQ — with no state machine to maintain, and it stays inside the always-free SQS tier (1M requests/month). The stages are:

| Queue | Consumer | Reserved concurrency | Retry / DLQ |
|---|---|---|---|
| `ingest-queue` | `ingest_handler` | 5 | 3 receives → `ingest-dlq` |
| `extract-queue` | `extract_handler` | 3 | 3 receives → `extract-dlq` |
| `categorize-queue` | `categorize_handler` | 3 | 3 receives → `categorize-dlq` |
| `publish-queue` | `publish_handler` (FIFO, MessageGroupId = user_id) | 2 | 3 receives → `publish-dlq` |

`publish-queue` is a FIFO queue keyed by user, which serializes aggregation and sheet publication per user. That plus the publish guard in the data model (below) satisfies Requirement 7.8 without optimistic-retry loops.

### Module boundaries

The single most important structural decision: **AWS never appears below the adapter layer.**

```
src/
  core/                  pure Python, zero boto3 imports, 100% unit/property tested
    models.py            frozen dataclasses: BillRecord, ExtractedFields, UserSettings, ...
    money.py             ISO 4217 minor units, integer arithmetic, formatting
    month.py             Month_Assigner rules (Requirement 5)
    dedupe.py            biller normalization, Duplicate_Key (Requirement 6)
    aggregate.py         Aggregation_Engine (Requirements 9, 10, 11)
    sheet.py             Sheet_Generator render + parse (Requirements 7, 8)
    summary.py           prompt build, figure validation, template fallback (Requirement 12)
    categorize.py        prompt build, response parse + domain clamp (Requirement 4)
    period.py            Reporting_Period parse + restriction (Requirement 16)
    status.py            Status transition table (Requirement 19)
  adapters/              thin, imperative, integration-tested with moto
    ddb.py               single-table repository
    objects.py           S3 get/put/copy/presign
    textract.py          AnalyzeExpense → ExtractedFields
    bedrock.py           InvokeModel wrapper
    mailer.py            SES send
  handlers/              Lambda entry points: parse event, call adapters + core, write back
    ingest_handler.py  extract_handler.py  categorize_handler.py
    publish_handler.py  api_handler.py  closeout_handler.py
```

A handler is allowed to contain orchestration and nothing else. If a line of code makes a decision about money, ordering, months, or duplicates, it belongs in `core`.

## Components and Interfaces

### Ingestion_Service (`handlers/ingest_handler.py`)

Triggered by S3 `ObjectCreated:*` under `uploads/` via SQS. Responsibilities: validate cheaply, claim idempotency, enforce quota, create the Bill_Record, hand off. **No paid API call happens until every guard has passed** (Requirement 21).

```python
def handle(event: SQSEvent, ctx: LambdaContext) -> BatchResponse: ...

def ingest_object(
    key: ObjectKey,                 # uploads/{user_id}/{upload_id}{ext}
    size_bytes: int,
    content_type: str,
    uploaded_at: datetime,          # UTC
    repo: BillRepository,
    objects: ObjectStore,
) -> IngestOutcome
```

Order of operations, all before Textract:

1. Parse `user_id` from the key prefix; reject a key that does not match `uploads/{user_id}/…` (Requirement 1.1).
2. `size_bytes > 10 * 1024 * 1024` → Status `failed`, reason `object_too_large` (1.5).
3. `content_type` outside `{image/jpeg, image/png, image/heic, application/pdf}` → Status `failed`, reason `unsupported_media_type` (1.3, 1.4). Media type is taken from the S3 object metadata and cross-checked against the magic bytes of the first 12 bytes read via a ranged `GetObject`, because `Content-Type` is client-supplied on a presigned PUT.
4. Stream the object, compute SHA-256 → `Content_Hash` (1.2).
5. Claim the hash: conditional put of the `HASH#{content_hash}` item. On `ConditionalCheckFailedException`, append this object key to the existing item's `object_keys` and stop (2.1, 2.2). This is the whole of idempotency — one atomic DynamoDB write, no read-then-write race.
6. Atomic counter increment on `QUOTA#{YYYY-MM}` with `ConditionExpression: count < 300`; on failure → Status `failed`, reason `quota_exceeded`, no extraction (21.1, 21.2).
7. Create the Bill_Record with Status `processing`, append an Audit_Log entry, enqueue exactly one `extract-queue` message with `MessageDeduplicationId = content_hash` (1.6, 2.3).

```python
@dataclass(frozen=True)
class IngestOutcome:
    bill_id: str
    status: Status
    reason: str | None
    enqueued: bool
```

### Extraction_Service (`handlers/extract_handler.py`, `adapters/textract.py`)

```python
def analyze_expense(bucket: str, key: str) -> TextractExpenseDoc: ...   # adapter, one API call

def map_expense_document(                                                # core, pure
    doc: TextractExpenseDoc,
    default_currency: str,
) -> ExtractedFields
```

`map_expense_document` is pure and holds all the interpretation logic, so the messy part of Textract mapping is unit-testable from recorded JSON fixtures:

- `document_type` classified as `bill` / `statement` / `receipt` from summary field presence: an `INVOICE_RECEIPT_DATE` plus `DUE_DATE` or a billing period → `bill`; `ACCOUNT_NUMBER` plus `PREVIOUS_BALANCE`/`PAYMENT` fields → `statement`; otherwise `receipt` (3.2).
- Field aliasing: `VENDOR_NAME` → `biller_name`, `INVOICE_RECEIPT_ID` → `bill_number`, `TOTAL`/`AMOUNT_DUE` → `amount_due` / `total_amount`, `SERVICE_START_DATE`/`SERVICE_END_DATE` → billing period (3.3, 3.4).
- Money: the detected text is parsed to integer minor units with the currency's exponent — never through `float` (3.5).
- Missing currency → first `Reporting_Currency` from User_Settings, currency confidence `0.0` (3.6).
- No monetary total → Status `needs_review`, reason `amount_not_found` (3.7).
- Every stored field carries its Textract confidence normalized to 0.0–1.0.

Correction merge (Requirements 2.4, 14.3) happens in core, once, and is reused by both the extraction and categorization stages:

```python
def merge_corrections(machine: ExtractedFields, corrections: Mapping[str, Any]) -> ExtractedFields
```

Because a corrected field always wins and `map_expense_document` is deterministic over the same bytes, re-running extraction stores identical values (2.4).

### Categorization_Service (`handlers/categorize_handler.py`, `core/categorize.py`)

```python
def build_category_prompt(fields: ExtractedFields, line_item_names: Sequence[str]) -> str  # core
def parse_category_response(raw: str) -> CategoryVerdict                                   # core
def invoke_model(prompt: str, *, max_tokens: int, temperature: float) -> str               # adapter

@dataclass(frozen=True)
class CategoryVerdict:
    category: Category           # always a member of Category_Domain
    confidence: float            # 0.0 when the response was unusable
    fallback_reason: str | None  # "not_json" | "out_of_domain" | "missing_field" | None
```

Exactly one Bedrock call per Bill_Record per processing attempt (21.3). If the record carries a Category correction, the model is not called at all (4.4). Bedrock usage details are in the section below.

### Month_Assigner (`core/month.py`)

```python
def assign_expense_month(
    fields: ExtractedFields,
    uploaded_at: datetime,          # tz-aware UTC
    tz: ZoneInfo,                   # User_Time_Zone
    corrected_month: str | None,
) -> MonthAssignment

@dataclass(frozen=True)
class MonthAssignment:
    month: str        # "YYYY-MM"
    rule: MonthRule   # BILLING_PERIOD_END | PURCHASE_DATE_FOR_BILL | PURCHASE_DATE | UPLOAD_DATE | CORRECTION
    reason: str | None
```

The rule cascade is evaluated in exactly this order and returns on the first match, which is what makes "exactly one Expense_Month" a total function (Requirement 5.1, Property 2):

| Order | Condition | Source | `rule` |
|---|---|---|---|
| 0 | `corrected_month` is set | the correction | `CORRECTION` (14.5) |
| 1 | `document_type ∈ {bill, statement}` and `billing_period_end` present | `billing_period_end` | `BILLING_PERIOD_END` (5.2) |
| 2 | `document_type ∈ {bill, statement}` and no `billing_period_end` and `purchase_date` present | `purchase_date` | `PURCHASE_DATE_FOR_BILL` (5.3) |
| 3 | `document_type = receipt` and `purchase_date` present | `purchase_date` | `PURCHASE_DATE` (5.4) |
| 4 | otherwise | `uploaded_at` | `UPLOAD_DATE`, reason `month_from_upload_date` (5.5) |

Every source instant is converted to `tz` before `strftime("%Y-%m")` (5.6). A date with no time component is treated as midnight in `tz` (Assumption 2). The chosen `rule` is stored on the Bill_Record (5.7). Default tz is `Asia/Kolkata`.

### Aggregation_Engine (`core/aggregate.py`)

The whole engine is one pure function over a list of records. No I/O, no clock except an injected `today`.

```python
def aggregate(
    records: Sequence[BillRecord],
    settings: UserSettings,
    today: date,                    # already in User_Time_Zone
    period: ReportingPeriod = ALL_MONTHS,
) -> AggregateSet

def is_included(rec: BillRecord) -> bool     # status in {confirmed, needs_review}, not deleted/duplicate

@dataclass(frozen=True)
class AggregateSet:
    category_subtotals: Mapping[tuple[str, str, Category], int]   # (month, currency, category) -> minor
    month_totals:       Mapping[tuple[str, str], int]             # (month, currency)            -> minor
    grand_totals:       Mapping[str, int]                         # currency                     -> minor
    deltas:             Mapping[tuple[str, str, Category], CategoryDelta]
    recurring:          Mapping[str, RecurringStats]              # normalized biller -> stats
    anomalies:          Sequence[Anomaly]
    largest_bill:       Mapping[tuple[str, str], str | None]      # (month, currency) -> bill_id
    needs_review_count: Mapping[str, int]                         # month -> count
    months:             Sequence[str]                             # ascending, contiguous over observed range

@dataclass(frozen=True)
class CategoryDelta:
    delta_minor: int
    pct: Decimal | Literal["new"] | None   # None when both sides are 0

@dataclass(frozen=True)
class Anomaly:
    flag: Literal["missing_expected_bill", "unusual_increase", "suspected_duplicate"]
    month: str
    currency: str | None
    category: Category | None
    biller: str | None
    bill_id: str | None
    detail: str
```

**One-pass computation.** A single iteration over `records` does all the accumulation:

```
for rec in records:
    if not is_included(rec): record it in the needs_review / duplicate / failed side-lists; continue
    category_subtotals[(month, currency, category)] += amount_minor
    biller_months[normalized_biller].add(month)
    biller_amounts[normalized_biller].append((month, amount_minor, day_of_month))
    largest_bill[(month, currency)] = max(current, (amount_minor, bill_id))
```

Then, derived strictly from those accumulators — no second scan of records:

- `month_totals[(m, c)] = Σ category_subtotals[(m, c, *)]` — Requirement 9.2 holds by construction, not by assertion.
- `grand_totals[c] = Σ month_totals[(*, c)]` — Requirement 9.3, likewise.
- `deltas[(m, c, cat)] = category_subtotals[(m, c, cat)] - category_subtotals[(prev(m), c, cat)]`, absent treated as `0` (10.2). `pct = (delta * 100) / previous` as a `Decimal` quantized to one decimal place when `previous > 0`; the literal `"new"` when `previous == 0 < current` (10.3, 10.4). `prev(m)` is the calendar-preceding month string, computed arithmetically, so a gap month is handled without a lookup table.
- `unusual_increase` attached to `(m, cat)` when `pct > settings.increase_threshold` (10.5).

Because each included record contributes to exactly one `(month, currency, category)` key and month/grand totals are folds of those keys, Requirement 9.5 and Properties 1 and 4 are structural. Currency is part of every key, so amounts of different currencies can never land in the same accumulator (9.4).

**Recurring and anomaly detection (Requirement 11), order-independent by construction.** Both come from `biller_months` and `biller_amounts`, which are sets and lists that are sorted before use — so upload order cannot reach the result (11.4, Property 15):

```python
def recurring_billers(records, current_month, tz_today) -> Mapping[str, RecurringStats]

@dataclass(frozen=True)
class RecurringStats:
    months_present: tuple[str, ...]        # sorted
    window_months: tuple[str, str, str]    # the 3 months preceding current_month
    mean_minor_by_currency: Mapping[str, int]
    latest_day_of_month: int
    is_recurring: bool
```

- `is_recurring` when `len(months_present ∩ window_months) >= 2` (11.1).
- `missing_expected_bill` when `is_recurring`, no included record in `current_month`, and `today.day > latest_day_of_month` (11.2).
- `unusual_increase` on a record when `amount_minor > mean_minor * (100 + threshold) / 100` using integer arithmetic (11.3).
- The mean itself is integer division of the window sum by the window count; the remainder is discarded deliberately and consistently so the comparison is reproducible.

**Reporting_Period restriction (Requirement 16).** `aggregate(..., period=…)` filters records by `expense_month ∈ period` *before* the pass, so the restricted totals are the totals of the restricted set by definition (Property 20). Deltas at the left edge of a range compare against the preceding month within the restriction only, treating an outside month as absent — consistent with 10.2's "absent subtotal is 0".

```python
def parse_period(raw: str | None, current_month: str) -> ReportingPeriod   # raises InvalidReportingPeriod
```

`start > end` raises, and the API maps that to HTTP 400 `invalid_reporting_period` (16.3). A missing value defaults to the current Expense_Month (16.6).

### Sheet_Generator (`core/sheet.py` + `handlers/publish_handler.py`)

Rendering is pure and total; publishing is the only part that touches S3.

```python
def sheet_rows(records: Sequence[BillRecord], agg: AggregateSet) -> list[SheetRow]   # core, ordered
def render_consolidated_sheet(rows: Sequence[SheetRow]) -> str                       # core, RFC 4180
def parse_consolidated_sheet(text: str) -> list[SheetRow]                            # core, inverse
def totals_from_detail_rows(rows: Sequence[SheetRow]) -> AggregateTotals             # core, cross-check

@dataclass(frozen=True)
class SheetRow:
    record_type: Literal["DETAIL","CATEGORY_TOTAL","CATEGORY_DELTA","MONTH_TOTAL",
                         "GRAND_TOTAL","NEEDS_REVIEW","SUSPECTED_DUPLICATE"]
    expense_month: str
    date: str            # "YYYY-MM-DD" or ""
    biller: str
    category: str
    currency: str
    amount: str          # fixed-point decimal string
    status: str
    note: str
```

The exact emission order (Requirement 8) — the function walks this list top to bottom and never sorts twice:

1. Header row, literally `record_type,expense_month,date,biller,category,currency,amount,status,note` (8.1).
2. For each Expense_Month in **ascending month string** order (8.2), a section containing, in this order (8.3):
   - `DETAIL` rows, ordered by ascending `category`, then ascending `date`, then ascending `bill_id` (8.4). `bill_id` is a ULID, so this final key is a total order and never ties.
   - `CATEGORY_TOTAL` rows, ordered by ascending `category`, then ascending `currency` (8.5).
   - `CATEGORY_DELTA` rows, same ordering, with the absolute change in `amount` and the percentage change in `note` (8.5, 10.6).
   - `MONTH_TOTAL` rows, ordered by ascending `currency`.
3. `GRAND_TOTAL` rows after the last month section, ascending `currency` (8.6).
4. `NEEDS_REVIEW` section, then `SUSPECTED_DUPLICATE` section, each ascending `expense_month` then `bill_id` (8.7). `needs_review` records also appear as `DETAIL` rows with `status = needs_review`, because they are Included (13.2); suspected duplicates appear **only** in their trailing section (6.6, 7.1) and never as `DETAIL`.

All sorting uses explicit key tuples of strings and integers, never locale collation, and the writer emits `\r\n` line endings with no trailing blank line. Amounts are rendered by `money.format_minor` using the exponent of the row's own currency (8.8). Any field containing `,`, `"`, or a line break is double-quoted with embedded quotes doubled (8.9). Given identical records the output is therefore byte-identical (8.10, Properties 13 and 14).

**Atomic publish with a concurrency guard (Requirements 7.6, 7.7, 7.8).** Every mutation — create, correct, delete, status change — increments `pending_version` on the user's `SHEET` item and enqueues a publish message. `publish_handler` then:

```python
def publish(user_id: str, repo: BillRepository, objects: ObjectStore, clock: Clock) -> PublishOutcome
```

1. Read `SHEET` → `v = pending_version`.
2. Read all Bill_Records for the user; run `aggregate` and `sheet_rows` / `render_consolidated_sheet`.
3. **Claim the publish slot**: `UpdateItem` on `SHEET` setting `published_version = v` with `ConditionExpression published_version < :v`. A run carrying a stale `v` fails here and exits without writing anything, so an older snapshot can never overwrite a newer one.
4. Write the bytes to `sheets/{user_id}/.tmp/expenses-{v}.csv`.
5. `CopyObject` from the temp key to `sheets/{user_id}/expenses.csv` — a single S3 operation that replaces the published object atomically; readers see either the old or the new complete file, never a partial one.
6. Delete the temp key.

If step 2, 4, or 5 throws, the previously published `expenses.csv` is untouched and still readable (19.5). Because the FIFO queue serializes by user and step 3 is a monotonic conditional write, two concurrent runs converge on the later state (7.8). The 60-second freshness requirement (7.6) is met by the queue being fed directly from the mutation rather than by any schedule.

### Summary_Writer (`core/summary.py`)

```python
def build_summary_prompt(month: str, view: MonthView) -> str        # core
def allowed_figures(view: MonthView) -> frozenset[str]              # core
def find_unauthorized_figures(text: str, allowed: frozenset[str]) -> list[str]   # core
def render_template_summary(month: str, view: MonthView) -> str     # core, always succeeds
def write_summary(month, view, model: TextModel) -> SummaryResult   # handler-level orchestration
```

`MonthView` is the slice of `AggregateSet` for one month: `month_totals`, all `category_subtotals`, all `deltas`, the largest included Bill_Record, and every `Anomaly` (12.2). Validation and fallback are described under Bedrock usage below. One Bedrock call per month per aggregation run, skipped entirely when a hash of the `MonthView` equals the hash stored on the previous run (21.4).

### API_Service (`handlers/api_handler.py`)

API Gateway HTTP API with a Cognito JWT authorizer. `user_id` is always taken from the validated `sub` claim and **never** from a path, query, or body parameter — that single rule is what makes cross-user access structurally impossible rather than a check that could be forgotten (Requirement 20.1, 20.2).

| Method | Path | Behaviour |
|---|---|---|
| POST | `/uploads/presign` | Returns a presigned PUT for `uploads/{sub}/{ulid}{ext}`, 15-minute expiry, `Content-Length` range and `Content-Type` pinned by condition (1.7, 20.6) |
| GET | `/bills?period=&status=` | Lists Bill_Records of the caller for a Reporting_Period |
| GET | `/bills/{bill_id}` | Single record; 404 if not owned |
| PATCH | `/bills/{bill_id}` | Correction (14.1) |
| DELETE | `/bills/{bill_id}` | Soft delete (15.1) |
| DELETE | `/bills/{bill_id}/object` | Hard-delete the stored image, keep the record (15.6) |
| POST | `/bills/{bill_id}/resolve-duplicate` | Body `{"distinct": true\|false}` → `confirmed` or `deleted` (6.4, 6.5) |
| POST | `/bills/{bill_id}/reprocess` | `failed` → `processing`, re-enqueue extraction (19.4) |
| GET | `/bills/{bill_id}/audit` | Audit_Log entries (22.6) |
| GET | `/totals?period=` | Month_Total, Category_Subtotal set, Category_Delta set, Grand_Total, Anomaly_Flag set, needs-review count (13.3, 16.5, 11.5) |
| GET | `/sheet?period=` | `period=all` → presigned GET of the published `expenses.csv`; any narrower period → CSV rendered on the fly from restricted records (16.2) |
| GET | `/anomalies?period=` | The Anomaly_Flag set for the Reporting_Period, serialized identically to the `anomalies` field of `/totals` (11.5) |
| GET | `/settings`, PUT `/settings` | User_Settings |

A read for a record whose owner is not the caller returns 404 with an empty body — not 403, which would itself confirm existence (20.2). Every mutating route appends to the Audit_Log and bumps `pending_version` before returning.

### Notification_Service (`handlers/closeout_handler.py`)

EventBridge Scheduler fires the handler **hourly**. The handler scans User_Settings and sends to a user only when, in that user's own time zone, the local time is 09:00 on the 2nd day of the month and no `CLOSEOUT#{prev_month}` marker exists (18.1). Hourly polling with a per-user marker is the simplest correct way to honour per-user time zones from a single schedule, and the conditional write on the marker makes it exactly-once even if the schedule double-fires.

```python
def due_users(settings: Sequence[UserSettings], now_utc: datetime) -> list[UserSettings]   # core, pure
def build_closeout(view: MonthView, summary_text: str, sheet_url: str) -> EmailMessage     # core, pure
```

The email carries Month_Total per currency, the Category_Subtotal breakdown, Category_Deltas, the needs-review count, every Anomaly_Flag, the Summary_Document text, and a presigned link to the sheet (18.2, 18.3). A month with no Included Bill_Record is skipped (18.6). A record whose Expense_Month already has a close-out marker is stamped `late_arrival`; the following month's email then carries a `revised prior month` section listing the revised total (18.5). Sending goes through SES; in a sandboxed account the recipient must be a verified identity, which is fine for a household deployment.

### Web_App

A single static page: Vite 5 build, vanilla ES modules plus `amazon-cognito-identity-js` for the hosted-UI redirect flow. No framework, because the page is one upload control, one totals panel, one filterable table, and one download button — a framework would be more build than feature for a weekend. Served from a private S3 bucket behind CloudFront with Origin Access Control, which also supplies the HTTPS origin Cognito requires. Covers Requirement 17.1–17.9: upload to the presigned URL, totals and category breakdown above the list, period selector (month / range / all), per-category deltas with percentages, needs-review count with a filter toggle, correction / delete / resolve-duplicate controls, download, live `processing` status, and the anomaly list.

## Data Models

### Money

One rule, applied everywhere: **money is a signed integer count of minor units, plus an ISO 4217 currency code.** No `float` appears anywhere in `core`. `Decimal` is used in exactly two places — parsing a decimal string from Textract into minor units, and computing a delta percentage — and never for a total.

```python
MINOR_UNIT_EXPONENT: Mapping[str, int] = {
    "JPY": 0, "KRW": 0, "VND": 0, "CLP": 0, "ISK": 0, "PYG": 0, "RWF": 0, "UGX": 0,
    "VUV": 0, "XAF": 0, "XOF": 0, "XPF": 0, "KMF": 0, "DJF": 0, "GNF": 0,
    "BHD": 3, "IQD": 3, "JOD": 3, "KWD": 3, "LYD": 3, "OMR": 3, "TND": 3,
}
DEFAULT_EXPONENT = 2

def exponent(currency: str) -> int: ...
def format_minor(amount_minor: int, currency: str) -> str: ...     # 123456, "INR" -> "1234.56"
def parse_to_minor(text: str, currency: str) -> int: ...           # "1,234.56" -> 123456, via Decimal
```

Aggregation keys always carry currency, so per-currency separation is a property of the key space rather than a check (Requirement 9.4, Property 4). No conversion between currencies exists anywhere in the system (Assumption 6).

### DynamoDB single-table design

One on-demand table, `expenses`, with `PK` / `SK` and two sparse GSIs.

| Item | PK | SK | Purpose |
|---|---|---|---|
| Bill_Record | `USER#{user_id}` | `BILL#{bill_id}` | the record itself |
| Content_Hash claim | `USER#{user_id}` | `HASH#{sha256}` | idempotency (2.1) |
| Duplicate_Key claim | `USER#{user_id}` | `DUP#{dup_hash}` | duplicate detection (6.1) |
| User_Settings | `USER#{user_id}` | `SETTINGS` | tz, currencies, email, threshold |
| Audit_Log entry | `USER#{user_id}` | `AUDIT#{bill_id}#{ts}#{seq}` | append-only history (22.1) |
| Upload quota counter | `USER#{user_id}` | `QUOTA#{YYYY-MM}` | 300/month (21.1) |
| Sheet publish guard | `USER#{user_id}` | `SHEET` | `pending_version` / `published_version` |
| Close-out marker | `USER#{user_id}` | `CLOSEOUT#{YYYY-MM}` | exactly-once email (18.1) |

Making the hash claim and the duplicate claim **items in the base table rather than GSI lookups** is the key move here. A conditional `PutItem` on `HASH#…` is a single atomic operation that both detects and claims, which is what Requirement 2's idempotency needs; a GSI lookup would be eventually consistent and would race. Every partition key is `USER#{user_id}`, so a user's entire dataset — records, claims, settings, audit — is one partition, retrievable in one `Query`, and IAM can restrict access by leading key (20.3, 20.5).

| Index | Key | Populated on | Serves |
|---|---|---|---|
| `GSI1` month index | `GSI1PK = USER#{user_id}#MONTH#{YYYY-MM}`, `GSI1SK = CAT#{category}#DT#{date}#BILL#{bill_id}` | Bill_Records with a non-`failed`, non-`deleted` status | query by Expense_Month, pre-sorted in the exact `DETAIL` row order of Requirement 8.4 |
| `GSI2` biller index | `GSI2PK = USER#{user_id}#BILLER#{normalized_biller}`, `GSI2SK = MONTH#{YYYY-MM}#BILL#{bill_id}` | Included Bill_Records | recurring-biller detection (11.1) |

Both GSIs are sparse: the attributes are written only on Bill_Records, so claims, audit rows, and settings never enter an index. `GSI1SK` deliberately encodes the sheet's sort order, so a period-restricted CSV request needs no in-memory sort. Billing is on-demand rather than provisioned — with two GSIs the always-free 25 WCU/25 RCU would be split three ways, and at 300 writes per user per month on-demand costs cents.

### Bill_Record attribute shape

```jsonc
{
  "PK": "USER#a1b2c3", "SK": "BILL#01HQ8ZK9…",
  "entity": "BILL",
  "bill_id": "01HQ8ZK9…",              // ULID: monotonic, gives a total tie-break order (8.4)
  "user_id": "a1b2c3",
  "status": "confirmed",               // processing|confirmed|needs_review|suspected_duplicate|failed|deleted
  "status_reason": null,               // unsupported_media_type|object_too_large|quota_exceeded|
                                       // amount_not_found|month_from_upload_date|<error code>
  "object_keys": ["uploads/a1b2c3/01HQ8ZK9….pdf"],   // grows when a byte-identical re-upload links here (2.1)
  "object_deleted": false,             // true after a hard image delete (15.6)
  "content_hash": "9f2c…",
  "uploaded_at": "2025-03-14T06:12:44Z",
  "size_bytes": 284119,
  "content_type": "application/pdf",

  "document_type": "bill",             // bill|statement|receipt
  "biller_name": "Tata Power",
  "biller_normalized": "tata power",   // trimmed, whitespace-collapsed, lower-cased (6.3)
  "bill_number": "TP-99215",
  "billing_period_start": "2025-02-01",
  "billing_period_end": "2025-02-28",
  "due_date": "2025-03-20",
  "purchase_date": null,
  "amount_minor": 248750,               // signed integer minor units
  "currency": "INR",
  "paid_flag": false,
  "line_items": [{ "name": "Energy charges", "amount_minor": 210000, "quantity": 1 }],

  "category": "Electricity",
  "expense_month": "2025-02",
  "month_rule": "BILLING_PERIOD_END",

  "confidences": { "biller_name": 0.97, "amount_minor": 0.99, "currency": 1.0,
                   "billing_period_end": 0.88, "category": 0.93 },
  "low_confidence_fields": [],          // fields below 0.80, cleared as corrections arrive (13.1, 13.4)
  "corrections": { "category": "Electricity" },   // corrected fields always win (14.2, 14.3)
  "anomaly_flags": ["unusual_increase"],
  "duplicate_of": null,                 // bill_id of the record whose Duplicate_Key was claimed first
  "late_arrival": false,                // (18.5)
  "attempts": 1,
  "created_at": "2025-03-14T06:12:45Z",
  "updated_at": "2025-03-14T06:13:02Z",
  "deleted_at": null,

  "GSI1PK": "USER#a1b2c3#MONTH#2025-02",
  "GSI1SK": "CAT#Electricity#DT#2025-02-28#BILL#01HQ8ZK9…",
  "GSI2PK": "USER#a1b2c3#BILLER#tata power",
  "GSI2SK": "MONTH#2025-02#BILL#01HQ8ZK9…"
}
```

### User_Settings and Audit_Log

```jsonc
// PK USER#a1b2c3, SK SETTINGS
{
  "entity": "SETTINGS",
  "user_id": "a1b2c3",
  "time_zone": "Asia/Kolkata",          // default (Assumption 2)
  "reporting_currencies": ["INR", "USD"],  // [0] is the fallback currency (3.6)
  "notification_email": "…@…",
  "increase_threshold_pct": 25,         // (Assumption 4)
  "confidence_threshold": 0.80,
  "created_at": "…", "updated_at": "…"
}

// PK USER#a1b2c3, SK AUDIT#01HQ8ZK9…#2025-03-14T06:13:02.114Z#0001
{
  "entity": "AUDIT",
  "bill_id": "01HQ8ZK9…",
  "at": "2025-03-14T06:13:02.114Z",
  "actor": "system" | "user:a1b2c3",
  "action": "status_change" | "correction" | "delete" | "object_delete" | "ingest" | "reprocess",
  "field": "expense_month",             // correction only
  "previous": "2025-03",                // previous Status for a status_change (22.1)
  "next": "2025-02",
  "reason": "correction_month_recompute"
}
```

Audit items are written with a conditional put on the sort key so a retried handler cannot double-append (19.6). The `seq` suffix disambiguates two changes inside the same millisecond.

### Duplicate_Key

```python
def normalize_biller(name: str) -> str:      # trim, collapse internal whitespace, casefold (6.3)
def duplicate_key(rec: BillRecord) -> tuple[str, str | None, str | None, str, int]
def duplicate_key_hash(key: tuple) -> str    # SHA-256 of a canonical join, safe as a sort key
```

After the Month_Assigner runs, the pipeline conditionally puts `DUP#{dup_hash}`. Success means this record owns the key. `ConditionalCheckFailedException` means an Included record already owns it, so this later-uploaded record becomes `suspected_duplicate` with `duplicate_of` set and the `suspected_duplicate` anomaly flag (6.1). Resolving as distinct clears the flag and sets `confirmed`; resolving as a repeat sets `deleted` (6.4, 6.5). When the owning record is deleted, its claim item is released so a future upload of the same bill is not wrongly flagged.

## Bedrock Usage

One model, `amazon.nova-lite-v1:0`, used for two jobs with strict contracts. Nova Lite is the cheapest Nova tier, is more than adequate for a 15-way classification and a 120-word paragraph, and both calls run at `temperature = 0` for reproducibility.

### Categorization contract

Request body to `InvokeModel`, `max_tokens = 64`:

```
System: You classify household bills into exactly one category.
        Reply with JSON only, no prose, no code fence.
User:   Allowed categories: Rent, Electricity, Water, Gas, Internet, Mobile, Insurance,
        Subscriptions, Groceries, Dining, Travel, Fuel, Healthcare, Education, Other.
        Bill:
          biller: Tata Power
          document_type: bill
          line_items: Energy charges, Fixed charges, Electricity duty
        Reply exactly: {"category": "<one allowed category>", "confidence": <0.0-1.0>}
```

`parse_category_response` is the only place the response is trusted, and it trusts nothing:

1. Strip any code fence, take the first balanced `{…}` span, `json.loads`.
2. Not valid JSON, or `category` missing → `Other`, confidence `0.0`, reason `not_json` / `missing_field`.
3. `category` not an exact member of `Category_Domain` after trimming → `Other`, confidence `0.0`, reason `out_of_domain` (4.2).
4. `confidence` missing or outside `[0.0, 1.0]` → clamp to `0.0`.

So the stored Category is a member of `Category_Domain` for **every possible byte sequence** the model can return, including empty and adversarial ones (Property 16). A category confidence below 0.80 sends the record to `needs_review` (13.1).

### Summary contract

`max_tokens = 220`. The prompt supplies only pre-computed, pre-formatted numbers — the model receives strings like `"1,234.56 INR"` that were rendered by `format_minor`, never raw records, and is instructed to copy figures verbatim and invent none (12.2, 12.3, 12.4).

The guard for Requirement 12.5 is mechanical rather than trusting:

```python
def allowed_figures(view: MonthView) -> frozenset[str]
def find_unauthorized_figures(text: str, allowed: frozenset[str]) -> list[str]
```

`allowed_figures` is the set of every numeric token the system itself computed for that month, in every rendering the prompt used: month totals, every category subtotal, every delta absolute value, every delta percentage, the largest bill amount, plus bare integers `0`–`100` that appear in ordinary prose and the month/year digits. `find_unauthorized_figures` extracts every numeric token from the returned text with a regex over digit groups (tolerating thousands separators and currency symbols), normalizes each to a canonical form, and returns those not in `allowed`. If the list is non-empty, the returned text is discarded and `render_template_summary` output is published instead, with reason `summary_figure_not_in_aggregate` (12.5). A Bedrock error or timeout takes the same fallback with reason `summary_model_unavailable` (12.6). The template renderer is pure, deterministic, and takes every figure straight from `MonthView`, so the published Summary_Document can never contain a number the Aggregation_Engine did not compute (Property 17).

## Security

- **Authentication.** Cognito User Pool with the hosted UI; API Gateway HTTP API JWT authorizer validates the token before the Lambda is invoked. No unauthenticated route exists on the API (20.1).
- **Per-user isolation, two layers.** At the API layer, `user_id` comes only from the JWT `sub` claim, and every DynamoDB call is scoped to `PK = USER#{sub}`; a cross-owner read returns 404 with no body (20.2). At the IAM layer, the API role's DynamoDB policy carries `dynamodb:LeadingKeys` condition on `${aws:PrincipalTag/user_id}` where session tagging applies, and the S3 policies are scoped to `uploads/{user_id}/*` and `sheets/{user_id}/*` prefixes so a bug in a handler still cannot reach another user's objects (20.5).
- **Buckets.** S3 Block Public Access fully on; bucket policy denies `s3:*` when `aws:SecureTransport` is `false` (HTTPS only) and denies any PUT without `aws:kms:…`/SSE headers. Default encryption SSE-S3 (`AES256`) on both buckets; DynamoDB encryption at rest is on by default (20.4). The web bucket is private and reachable only through CloudFront OAC.
- **Presigned URLs.** Write-only (`PUT`), key fixed by the API to `uploads/{sub}/{ulid}{ext}` so the client cannot choose a prefix, 900-second expiry, and conditions pinning `Content-Type` to the accepted set and `Content-Length` to ≤ 10 MB (1.7, 20.6). Download URLs are `GET`-only, single-object, 300-second expiry.
- **Least privilege.** Six Lambda roles, one per handler, each granted only what it needs: the ingestion role gets `s3:GetObject` on `uploads/*` and nothing on `sheets/*`; the extraction role gets `textract:AnalyzeExpense` and `s3:GetObject`; the categorization role gets `bedrock:InvokeModel` on the single Nova Lite model ARN; the publish role gets `s3:PutObject`, `s3:CopyObject`, `s3:DeleteObject` on `sheets/*` and read on the table; the close-out role gets `ses:SendEmail` restricted to the verified identity. No role carries a wildcard resource.
- **Logs.** A single `log_safe` helper is the only sanctioned logging entry point. It emits structured JSON with `bill_id`, `status`, `duration_ms`, and error codes, and is written so amounts, biller names, and user identifiers are simply not parameters it accepts — `user_id` is replaced by a per-deployment HMAC of the id so a record can still be traced without the identifier appearing (20.7). Textract and Bedrock raw responses are never logged. CloudWatch log retention is 14 days.

## Cost and Abuse Controls

| Control | Mechanism | Requirement |
|---|---|---|
| Bounded concurrency | Reserved concurrency 5 / 3 / 3 / 2 on the four pipeline Lambdas, 10 on the API | 21 |
| Size rejection before any paid call | `size_bytes > 10 MB` checked from the S3 event record, before `GetObject` | 1.5 |
| Media-type rejection before any paid call | Metadata + magic-byte check on a 12-byte ranged read, before Textract | 1.3, 1.4 |
| Presigned-URL ceiling | `Content-Length` condition ≤ 10 MB on the presigned PUT, so an oversized upload is refused by S3 itself | 20.6 |
| Upload quota | Conditional atomic counter on `QUOTA#{YYYY-MM}`, limit 300, extraction skipped on failure | 21.1, 21.2 |
| One Textract call per record per pass | Extraction is the only caller; the record's `attempts` counter caps passes at 3 | 19.1, 21.3 |
| One Bedrock call per record per pass | Categorization skips the call entirely when a Category correction exists | 4.4, 21.3 |
| One Bedrock call per month per run | `MonthView` hash compared with the previous run; unchanged → no call | 21.4 |
| Storage decay | S3 lifecycle: `uploads/` → Standard-IA at 90 days, temp keys under `sheets/*/.tmp/` expire at 1 day, incomplete multipart uploads aborted at 7 days | 21.6 |
| Spend alarm | AWS Budgets monthly budget of 20 USD at 80% and 100% actual, plus a CloudWatch billing alarm to an SNS topic | 21.5 |

Free-tier posture: Lambda (1M requests, 400k GB-s), SQS (1M requests), DynamoDB on-demand at trivial volume, S3 (5 GB), CloudFront (1 TB out), SES (3k messages via Lambda). The genuinely metered services are Textract `AnalyzeExpense` (first 100 pages/month free for 3 months, then ~1.5 cents/page) and Bedrock Nova Lite (fractions of a cent per call). At 300 uploads/month the deployment sits well inside the 20 USD alarm.

## Error Handling

### Retry strategy

Every stage consumes from SQS with `maxReceiveCount = 3` (`Retry_Limit`), so a throw becomes an automatic redrive. Backoff is explicit rather than relying on the default visibility timeout: the handler sets `ChangeMessageVisibility` to `2 ** attempt` seconds (2, 4, 8) on failure, giving exponential backoff from 2 seconds (19.1). `attempts` is also stored on the Bill_Record so the count survives queue-level surprises.

On the third failure the message lands in the stage DLQ, the Bill_Record moves to `failed`, and the error reason is recorded on the record and in the Audit_Log (19.2). A `failed` record is excluded from every total and is returned by the API with its reason (19.3). `POST /bills/{id}/reprocess` resets `attempts`, sets `processing`, and re-enqueues extraction (19.4). A DLQ depth above 0 raises an alarm (22.4), as does any record sitting in `processing` for more than 15 minutes, detected by a small CloudWatch metric emitted from the hourly close-out handler's sweep (22.5).

Idempotency under partial writes (19.6) rests on three things already in the design: the conditional hash claim, conditional audit appends, and full recomputation of aggregates rather than incremental updates. Replaying any stage over the same bytes converges on the same record state.

Errors from Textract and Bedrock are separated into retryable (`ThrottlingException`, `ProvisionedThroughputExceededException`, 5xx, timeouts) — which throw and let SQS redrive — and non-retryable (`UnsupportedDocumentException`, `InvalidParameterException`, `DocumentTooLargeException`) — which go straight to `failed` with a specific reason, because a fourth attempt would only cost money. A Bedrock failure in categorization is non-fatal to the record: the category falls back to `Other` at confidence 0.0, the record goes to `needs_review`, and the pipeline continues so the bill still reaches the sheet.

### Status state machine

```mermaid
stateDiagram-v2
    [*] --> processing : object created, guards passed

    processing --> failed : unsupported_media_type / object_too_large /
    processing --> failed : quota_exceeded / retry limit reached
    processing --> needs_review : confidence &lt; 0.80 or amount_not_found
    processing --> suspected_duplicate : Duplicate_Key already claimed
    processing --> confirmed : extraction + categorization clean

    needs_review --> confirmed : all low-confidence fields corrected
    needs_review --> suspected_duplicate : correction produces an existing Duplicate_Key
    needs_review --> deleted : user deletes

    confirmed --> needs_review : correction lowers confidence / reprocess flags a field
    confirmed --> suspected_duplicate : correction produces an existing Duplicate_Key
    confirmed --> deleted : user deletes

    suspected_duplicate --> confirmed : user resolves as a distinct bill
    suspected_duplicate --> deleted : user resolves as a repeat

    failed --> processing : user requests reprocessing
    failed --> deleted : user deletes

    deleted --> deleted : delete again (no-op, totals unchanged)
```

Any transition not drawn here is rejected by `core/status.py`:

```python
ALLOWED: Mapping[Status, frozenset[Status]]
def can_transition(current: Status, target: Status) -> bool
def transition(rec: BillRecord, target: Status, reason: str | None, actor: str) -> BillRecord
```

`transition` returns a new record and an Audit_Log entry, and is the only function permitted to change `status`. Re-deleting an already-`deleted` record is an explicit allowed self-loop that changes nothing (15.5, Property 8). No transition out of `deleted` other than the self-loop exists, so a soft delete is final for aggregation purposes.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system — essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

The 20 properties enumerated in requirements.md are the authority. They are restated here in the property-annotation format, consolidated where one subsumes another, and each is bound to the pure `core` function that will carry its test.

### Property 1: Totals are an exact integer fold

*For any* set of Bill_Records, for every Expense_Month and currency, the sum of the Category_Subtotal values equals the Month_Total exactly, and the sum of the Month_Total values across all Expense_Months equals the Grand_Total exactly, with no floating-point drift.

**Validates: Requirements 9.1, 9.2, 9.3**

### Property 2: Expense_Month assignment is a total function

*For any* set of Bill_Records, every record whose Status is not `failed` and not `deleted` is assigned exactly one Expense_Month, the recorded `month_rule` matches the rule that the requirement cascade selects for that record's fields, and no record contributes to the Month_Total of two different Expense_Months.

**Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 9.5**

### Property 3: DETAIL rows partition the Included set

*For any* set of Bill_Records, the `DETAIL` rows of the Consolidated_Sheet grouped by Expense_Month form exactly a partition of the Included Bill_Records: every Included record appears in exactly one group exactly once, and no `DETAIL` row exists that does not correspond to an Included record.

**Validates: Requirements 7.1, 7.2, 9.5, 9.6, 13.2**

### Property 4: Currencies never mix

*For any* set of Bill_Records spanning multiple currencies, no total mixes amounts of different currencies, and the per-currency totals computed over the whole set are equal to the totals computed independently over each currency's subset.

**Validates: Requirements 9.4**

### Property 5: Category_Delta equals the difference of adjacent subtotals

*For any* set of Bill_Records and every Expense_Month, Category, and currency, the reported Category_Delta equals that month's Category_Subtotal minus the immediately preceding month's Category_Subtotal with an absent subtotal treated as 0; the percentage change equals the delta divided by the preceding subtotal rounded to one decimal place when the preceding subtotal is positive, and is the literal `new` when the preceding subtotal is 0 and the current is positive; and `unusual_increase` is attached exactly when the percentage change exceeds the Increase_Threshold.

**Validates: Requirements 10.1, 10.2, 10.3, 10.4, 10.5**

### Property 6: A month move conserves the Grand_Total

*For any* Bill_Record and any Correction to a date or to the Expense_Month that moves that record from month A to month B, the Month_Total of A decreases by exactly the record amount, the Month_Total of B increases by exactly the record amount, every other Month_Total is unchanged, and the Grand_Total for that currency is unchanged.

**Validates: Requirements 14.4, 14.5, 14.6**

### Property 7: Deletion subtracts exactly once and is idempotent

*For any* set of Bill_Records and any Included record in it, deleting that record decreases the Month_Total of exactly that record's Expense_Month and the Grand_Total of exactly that record's currency by exactly its amount, leaves every other total unchanged, removes it from every section of the sheet, and deleting it a second time produces the identical record state and identical totals.

**Validates: Requirements 15.1, 15.2, 15.3, 15.5**

### Property 8: Corrections win over machine values

*For any* Bill_Record carrying a Correction and *for any* number of subsequent extraction and categorization reprocessing runs, every read, aggregation, and sheet generation reports the corrected value for the corrected field.

**Validates: Requirements 2.4, 4.4, 14.2, 14.3**

### Property 9: Processing is idempotent under repeated delivery

*For any* upload event delivered N times with N ≥ 1, the resulting Bill_Record set, all totals, and the Consolidated_Sheet bytes are equal to the result of a single delivery; byte-identical re-uploads collapse onto one Bill_Record by Content_Hash and change no total.

**Validates: Requirements 2.1, 2.2, 2.3**

### Property 10: Suspected duplicates contribute zero

*For any* set of Bill_Records, a record with Status `suspected_duplicate` contributes 0 to every Category_Subtotal, Month_Total, Grand_Total, and Category_Delta while it holds that Status, so two uploads sharing a Duplicate_Key are counted once even when their bytes differ; biller comparison is invariant to leading and trailing whitespace, internal whitespace runs, and letter case.

**Validates: Requirements 6.1, 6.2, 6.3, 6.6, 9.6**

### Property 11: Duplicate resolution conserves value

*For any* Bill_Record with Status `suspected_duplicate`, resolving it as a distinct Bill increases its Expense_Month total and its currency's Grand_Total by exactly its amount, and resolving it as a repeat leaves every total unchanged.

**Validates: Requirements 6.4, 6.5**

### Property 12: Sheet output is order-independent and byte-stable

*For any* set of Bill_Records and *for any* permutation of the order in which those records were created or supplied, the Sheet_Generator produces byte-identical Consolidated_Sheet content, and running it twice over an unchanged set produces byte-identical content.

**Validates: Requirements 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.10, 7.7**

### Property 13: Sheet serialization round-trips

*For any* set of Bill_Records, including biller names and notes containing commas, double quotes, and line breaks, parsing the generated Consolidated_Sheet and regenerating it from the parsed rows yields byte-identical content, and the totals recomputed from the parsed `DETAIL` rows equal the `CATEGORY_TOTAL`, `MONTH_TOTAL`, and `GRAND_TOTAL` rows present in the file; every amount string equals the fixed-point rendering of its Amount_Minor under its own currency's minor-unit exponent.

**Validates: Requirements 8.1, 8.8, 8.9, 9.2, 9.3**

### Property 14: Recurring detection is order-independent

*For any* set of Bill_Records and *for any* permutation of upload order, the Recurring_Biller set and the Anomaly_Flag set are identical, a biller is classified recurring exactly when it has Included records in at least 2 of the 3 months of the Recurrence_Window, `missing_expected_bill` is raised exactly when a Recurring_Biller has no Included record in the current month and the current day of month exceeds the latest day of month observed in the window, and `unusual_increase` is attached to a record exactly when it exceeds the window mean by more than the Increase_Threshold.

**Validates: Requirements 11.1, 11.2, 11.3, 11.4**

### Property 15: Stored Category is always in the domain

*For any* byte sequence returned by Amazon Bedrock, including malformed JSON, truncated output, and out-of-domain labels, the Category stored on a Bill_Record is a member of the Category_Domain, and a fallback assignment carries confidence 0.0.

**Validates: Requirements 4.1, 4.2, 4.3**

### Property 16: The summary never states a number the system did not compute

*For any* Aggregate_Set and *for any* text returned by Amazon Bedrock, every monetary figure and percentage in the published Summary_Document is drawn from that Aggregate_Set; a returned text containing a figure absent from the Aggregate_Set is discarded in favour of the template rendering, and a model error also yields the template rendering.

**Validates: Requirements 12.4, 12.5, 12.6**

### Property 17: No Bill_Record is ever lost

*For any* injected failure at any pipeline step, the Bill_Record ends in one of `processing`, `confirmed`, `needs_review`, `suspected_duplicate`, or `failed`; no transition outside the allowed transition table occurs; retrying after a partial write yields the same record state as a single successful attempt; and the previously published Consolidated_Sheet remains readable.

**Validates: Requirements 19.1, 19.2, 19.3, 19.5, 19.6, 7.8**

### Property 18: Reporting_Period restriction is exact

*For any* Reporting_Period, the totals returned equal the totals computed over exactly those Bill_Records whose Expense_Month falls inside the period, the sum of the returned Month_Total values equals the returned Grand_Total, a start later than the end is rejected as `invalid_reporting_period`, and an empty period yields a sheet of the header row plus a zero `GRAND_TOTAL` row for the first Reporting_Currency.

**Validates: Requirements 16.1, 16.2, 16.3, 16.4, 16.5, 16.6**

### Property 19: Cross-user access returns nothing

*For any* pair of distinct Users and any Bill_Record, Sheet_Set, total, or Summary_Document owned by one of them, a request from the other returns HTTP 404 with no owned content, and no total computed for one User includes a Bill_Record of another User.

**Validates: Requirements 20.1, 20.2, 20.3**

### Property 20: Needs-review records count and are labelled

*For any* set of Bill_Records, a record whose stored Confidence_Score falls below 0.80 holds Status `needs_review` with each offending field recorded, is included in every total, appears as a `DETAIL` row whose status column reads `needs_review`, is counted in the needs-review count for its month, and becomes `confirmed` exactly when a Correction has been supplied for every recorded low-confidence field.

**Validates: Requirements 13.1, 13.2, 13.3, 13.4**

## Testing Strategy

Two layers, and the split is deliberate: the pure `core` package carries the property-based tests because its functions are total, deterministic, and fast; the adapter and infrastructure layers get a small number of example-based integration and configuration tests, because running them 100 times would cost money and prove nothing new.

### Tooling

- `pytest` 8.3.x as the runner, `hypothesis` 6.112.x for property-based tests, `moto` 5.0.x for DynamoDB/S3/SQS/SES fakes, `pytest-cov` for coverage.
- Property tests run **at least 100 examples** each (`@settings(max_examples=100)`), with a shared strategy module `tests/strategies.py` producing `BillRecord` sets whose generators deliberately include: multiple currencies, zero-exponent (JPY) and three-exponent (KWD) currencies, biller names containing commas, double quotes, newlines, and mixed case with irregular whitespace, missing dates on both bills and receipts, month gaps, negative amounts (refunds), records in every Status, duplicate `Duplicate_Key` groups, confidence values at exactly `0.80` and just below, instants within an hour of a month boundary in several time zones, and upload counts at 299/300/301. Those generators are how the boundary criteria — Requirements 1.5, 3.6, 3.7, 5.6, 8.9, 10.4, 13.1, 16.3, 21.1 — get covered without a separate test each.
- Every property test carries a tag comment naming the design property:
  `# Feature: receipt-to-spreadsheet, Property 12: Sheet output is order-independent and byte-stable`
- Each design property is implemented by exactly one property-based test.

### Properties as property-based tests over pure functions

| Property | Test target (all pure, in-memory) |
|---|---|
| 1 Totals fold | `core.aggregate.aggregate` |
| 2 Month assignment total function | `core.month.assign_expense_month` + `aggregate` |
| 3 DETAIL partition | `core.sheet.sheet_rows` |
| 4 Currency separation | `core.aggregate.aggregate` over a partitioned generated set |
| 5 Category_Delta | `core.aggregate.aggregate` |
| 6 Month move conserves grand total | `core.models.apply_correction` + `aggregate` |
| 7 Deletion subtracts once, idempotent | `core.status.transition` + `aggregate` |
| 8 Corrections win | `core.models.merge_corrections` + `aggregate` + `sheet_rows` |
| 9 Idempotent processing | pure model of the hash-claim decision (`core.dedupe.claim_outcome`) + `aggregate` |
| 10 Duplicates contribute zero | `core.dedupe` + `aggregate` |
| 11 Duplicate resolution | `core.status.transition` + `aggregate` |
| 12 Order-independent bytes | `core.sheet.render_consolidated_sheet` over permuted input |
| 13 CSV round-trip | `render_consolidated_sheet` ↔ `parse_consolidated_sheet` + `totals_from_detail_rows` |
| 14 Recurring order-independence | `core.aggregate.recurring_billers` over permuted input |
| 15 Category domain clamp | `core.categorize.parse_category_response` over arbitrary text |
| 16 Summary figure guard | `core.summary.find_unauthorized_figures` + `render_template_summary` |
| 18 Reporting_Period restriction | `core.period.parse_period` + `aggregate(period=…)` |
| 20 Needs-review labelling | `core.aggregate` + `core.sheet` + confidence evaluation |

Property 15 is the clearest case for PBT in the whole design: the input is an arbitrary string, and the assertion — the result is always in a 15-element set — must hold for every string a model could emit. Hypothesis generates raw text, near-miss JSON, and out-of-domain labels far more aggressively than hand-written examples would.

### Properties needing a harness rather than pure generation

- **Property 17 (survival of failures)** becomes a fault-injection test over an in-memory pipeline: a `moto`-backed repository plus fake Textract/Bedrock adapters, with Hypothesis choosing which step throws and on which attempt. The assertion is on terminal Status membership, transition-table legality, and the readability of the previously published sheet. 100 examples is cheap because nothing leaves the process.
- **Property 19 (authorization)** becomes an example-based test matrix over the API handler with two synthetic JWT claim sets across every route — roughly 26 cases. It is not property-generated because the interesting variation is the route list, which is finite and enumerable, not an input space.

### Example-based unit tests

Kept few and targeted, on things properties do not pin down:

- Textract mapping from recorded `AnalyzeExpense` JSON fixtures: one bill, one statement, one receipt, one document with no total, one with no currency (Requirements 3.2–3.7).
- Money formatting boundaries: `JPY` 0-exponent, `KWD` 3-exponent, negative amounts, zero.
- Empty-period sheet: header row plus a zero `GRAND_TOTAL` for the first Reporting_Currency (16.4).
- `due_users` across a DST boundary and across the date line (18.1).
- Close-out skipped for a month with no Included records (18.6); `late_arrival` stamping and the `revised prior month` section (18.5).

### Integration tests (1–3 examples each, moto-backed)

- Ingestion guards: oversized object, unsupported media type, quota exhaustion — each ends `failed` with the right reason and makes **zero** Textract calls (asserted on the fake).
- Hash claim race: two concurrent ingests of identical bytes produce one Bill_Record and one linked extra object key.
- Publish path: temp key written, published key replaced, temp key deleted, stale-version run makes no S3 write at all (7.7, 7.8).
- Failure-to-DLQ: three throws move the record to `failed` and the message to the DLQ (19.2).
- Reprocess: `failed` → `processing` and one new extraction message (19.4).

### Configuration and smoke tests

Single-execution assertions over the synthesized SAM template — cheap, and they catch the security regressions that matter most:

- Both buckets have Block Public Access fully enabled, default encryption on, and a `aws:SecureTransport: false` deny statement (20.4).
- No Lambda role policy contains `Resource: "*"`; the Bedrock policy names exactly one model ARN (20.5).
- Every pipeline Lambda has reserved concurrency set and a DLQ configured (19.2, 21).
- Lifecycle rules exist for `uploads/` transition at 90 days and `.tmp/` expiry at 1 day (21.6).
- The budget alarm exists at 20 USD (21.5).
- CloudWatch alarms exist for DLQ depth > 0 and stuck-`processing` count > 0 (22.4, 22.5).
- A `log_safe` lint test greps the source for direct `logger.info(f"…")` interpolation and fails on any logging call outside the helper (20.7).

Requirements 17.1–17.9 (Web_App) and 22.2–22.3 (metric emission) are verified by manual checklist and one CloudWatch dashboard review rather than automated tests — a weekend-scoped front end does not earn a browser-automation harness.

## Technology Choices

| Concern | Choice | Note |
|---|---|---|
| IaC | **AWS SAM** (`sam-cli` 1.13x, template `AWS::Serverless-2016-10-31`) | picked over CDK: the stack is six Lambdas, two buckets, one table, four queues, an HTTP API, a schedule, and SES — all first-class SAM resources. `sam local invoke` with a saved S3 event gives the fastest weekend feedback loop, and there is no bootstrap stack or second language toolchain to maintain. CDK's typed constructs would pay off on a larger surface; here they are overhead. |
| Lambda runtime | Python 3.12, `arm64` | arm64 is ~20% cheaper per GB-s; `zoneinfo` is stdlib, which the Month_Assigner needs |
| AWS SDK | `boto3` 1.35.x (pinned in `requirements.txt`, bundled version used at runtime) | |
| Extraction | Amazon Textract `AnalyzeExpense` | purpose-built for bills and receipts; returns summary fields and line items in one call |
| Categorization + prose | Amazon Bedrock `amazon.nova-lite-v1:0`, `temperature = 0` | cheapest Nova tier, deterministic settings |
| Data | DynamoDB single table, on-demand, PITR on | |
| Objects | S3, SSE-S3, versioning off, lifecycle rules on | |
| Queueing | SQS standard for ingest/extract/categorize, SQS FIFO for publish | FIFO group = user_id serializes sheet publication |
| API | API Gateway HTTP API v2 + JWT authorizer | ~70% cheaper than REST API and the JWT authorizer is built in |
| Auth | Cognito User Pool + hosted UI | 50k MAU free tier |
| Email | Amazon SES | verified identity, sandbox is sufficient for a household |
| Schedule | EventBridge Scheduler, hourly cron | per-user time zones resolved in code |
| Front end | Vite 5, vanilla ES modules, `amazon-cognito-identity-js` 6.3.x, S3 + CloudFront OAC | |
| Tests | pytest 8.3.x, hypothesis 6.112.x, moto 5.0.x | |

## Design Decisions

Assumptions made while writing this design, recorded so they can be challenged without re-reading the code.

1. **Weekend scope is enforced by the critical path.** The must-have path is upload → analyze → one consolidated sheet with monthly totals and a grand total. Requirement 7.9 (XLSX workbook) and Requirement 18.7 (mid-month note) are **[Optional]** and are not built in the first pass. The XLSX writer, if added later, consumes the same `sheet_rows` output, so it costs a new renderer and no change to aggregation. The mid-month note reuses `build_closeout` with a different `due_users` predicate and no extra model call.
2. **SAM over CDK.** Justified in the table above. The consequence is that infrastructure assertions are made against the synthesized template rather than through CDK's assertion library.
3. **SQS chaining over Step Functions.** Gives per-stage concurrency, backoff, and DLQ with less moving machinery. If the pipeline grows branches or human-approval steps, Step Functions becomes the better answer.
4. **Full recompute per change, not incremental totals.** At ≤300 records per user per month, reading a user's whole partition and recomputing is a few milliseconds and makes Requirements 14.6 and 15.2 fall out of the design instead of being maintained by hand. This is the single largest correctness win available and it is bought with negligible cost.
5. **Hash and Duplicate_Key claims are base-table items, not GSI queries.** A conditional `PutItem` is atomic and strongly consistent; a GSI read is neither. This is what makes idempotency (Requirement 2) actually hold under concurrent delivery rather than merely usually hold.
6. **`bill_id` is a ULID.** Requirement 8.4 needs a final tie-break key with a total order and no collisions. A ULID is lexicographically sortable by creation time, so the tie-break is also stable and meaningful.
7. **Publish guard is a monotonic conditional write claimed *before* the S3 copy.** An older snapshot fails the condition and never touches the published key, which is a stronger reading of Requirement 7.8 than "last writer wins".
8. **Suspected duplicates are excluded from `DETAIL` rows.** Requirement 7.2 scopes `DETAIL` to Included records and 6.6 puts duplicates in their own section, so listing them twice would double-count them visually even though the totals stay right.
9. **Deltas at a period boundary compare only inside the restriction.** Requirement 16.2 says totals are computed over the restriction, and 10.2 says an absent preceding subtotal is 0. The left-edge month of a range therefore shows the current subtotal as its delta. Reading outside the restriction would contradict 16.2.
10. **Recurring-window means are integer division with the remainder discarded.** Keeps the comparison inside integer arithmetic per Requirement 9.1 and Assumption 5. The sub-minor-unit error is irrelevant against a 25% threshold.
11. **Nova Lite, temperature 0, both calls.** Reproducible outputs make the categorization and summary tests stable, and Lite is ample for a 15-way label and a 120-word paragraph.
12. **The summary figure guard is a token whitelist, not a model instruction.** Requirement 12.5 demands enforcement, and only mechanical validation of the returned text can deliver it. False positives cost a template-rendered summary, which is an acceptable trade against ever publishing a number the system did not compute.
13. **`user_id` comes only from the JWT `sub`.** No route accepts a user identifier in any position. Per-user isolation then cannot be forgotten in a new route.
14. **Hourly close-out schedule with a per-user marker.** One schedule serves every time zone, and the conditional marker write makes the send exactly-once.
15. **Media type is verified against magic bytes.** `Content-Type` on a presigned PUT is client-supplied and therefore untrusted; a 12-byte ranged read costs nothing and closes the gap before any Textract spend.
16. **`user_id` is HMAC-pseudonymized in logs.** Requirement 20.7 forbids user identifiers in logs, but debugging needs a stable correlator. A per-deployment HMAC satisfies both.
17. **Default time zone `Asia/Kolkata`, default currency the first entry of `reporting_currencies`.** Follows Assumptions 2 and 6 from requirements.md.
18. **Text-heavy PDFs are processed as a single Textract call regardless of page count.** Multi-page statements are one Bill (Assumption 12), so no page-splitting logic exists.
