# Implementation Plan: receipt-to-spreadsheet

## Overview

Implementation follows the module boundaries from design.md strictly, in this order: **`core` (pure, zero boto3) → `adapters` (thin, moto-tested) → `handlers` (Lambda entry points) → infrastructure (SAM) → front end.** Everything that decides about money, months, ordering, duplicates, or status lives in `core` and is built and property-tested before a single AWS call exists in the repo.

Sequencing inside that order is driven by the must-have path so it is demoable end to end as early as possible:

> upload to S3 → Textract extraction → Bedrock categorization → DynamoDB → consolidated `expenses.csv` with per-month totals and a grand total → download

Tasks 1–14 constitute that path and are the **minimum submittable build** (see "Cut line" below). Recurring-biller detection, anomaly flags, the prose summary, the close-out email, and the reporting-period selector come after it in tasks 15–19. The two **[Optional]** items from requirements.md (XLSX workbook 7.9, mid-month note 18.7) are last, in task 20.

Language and tooling: Python 3.12 (arm64 Lambda), `pytest` 8.3.x, `hypothesis` 6.112.x, `moto` 5.0.x, AWS SAM. Every property-based test runs `@settings(max_examples=100)` at minimum and carries the design's tag comment, for example:

```python
# Feature: receipt-to-spreadsheet, Property 12: Sheet output is order-independent and byte-stable
```

One property-based test per numbered design property, 20 properties, 20 tests.

## Tasks

- [x] 1. Project scaffolding and core models
  - [x] 1.1 Create the repository layout and test tooling
    - Create `src/core/`, `src/adapters/`, `src/handlers/`, `src/obs/`, `tests/`, `tests/properties/`, `tests/integration/`, `tests/fixtures/`, `web/`
    - Write `pyproject.toml` pinning `pytest==8.3.*`, `hypothesis==6.112.*`, `moto==5.0.*`, `pytest-cov`, `boto3==1.35.*`, target Python 3.12
    - Write `tests/conftest.py` registering a Hypothesis profile `default` with `max_examples=100`, `deadline=None`, and a `ci` profile at 500 examples
    - Add a `ruff`/import-boundary check that fails if any module under `src/core/` imports `boto3` or `botocore`
    - _Requirements: 9.1_

  - [x] 1.2 Implement `src/core/models.py` frozen dataclasses and enums
    - `BillRecord`, `ExtractedFields`, `LineItem`, `UserSettings`, `MonthAssignment`, `MonthRule`, `IngestOutcome` as frozen dataclasses matching the attribute shape in design.md
    - `Status` enum: `processing`, `confirmed`, `needs_review`, `suspected_duplicate`, `failed`, `deleted`
    - `CATEGORY_DOMAIN` as a frozen 15-member set and a `Category` type alias
    - `DEFAULT_TIME_ZONE = "Asia/Kolkata"`, `CONFIDENCE_THRESHOLD = 0.80`, `DEFAULT_INCREASE_THRESHOLD_PCT = 25`
    - _Requirements: 4.1, 5.7, 13.1, 20.3_

  - [x] 1.3 Implement `tests/strategies.py` shared Hypothesis strategies
    - `bill_records()` generating sets that include: multiple currencies, `JPY` (0-exponent) and `KWD` (3-exponent), biller names containing commas, double quotes, newlines, mixed case and irregular whitespace, missing dates on both bills and receipts, month gaps, negative amounts, every `Status` value, groups sharing a `Duplicate_Key`, confidence values at exactly `0.80` and just below, instants within an hour of a month boundary in several time zones
    - `user_settings()`, `expense_months()`, `currencies()`, `model_response_text()` for arbitrary/near-miss-JSON Bedrock output
    - _Requirements: 1.5, 3.6, 3.7, 5.6, 8.9, 10.4, 13.1, 21.1_

- [x] 2. Money arithmetic and expense-month assignment
  - [x] 2.1 Implement `src/core/money.py`
    - `MINOR_UNIT_EXPONENT` table, `DEFAULT_EXPONENT = 2`, `exponent(currency)`
    - `format_minor(amount_minor, currency)` producing the fixed-point decimal string for the row currency
    - `parse_to_minor(text, currency)` parsing via `Decimal`, never `float`, tolerating thousands separators and currency symbols
    - _Requirements: 3.5, 8.8, 9.1_

  - [ ]* 2.2 Write unit tests for money boundaries
    - `JPY` 0-exponent, `KWD` 3-exponent, negative amounts, zero, round-trip `parse_to_minor` ∘ `format_minor`
    - _Requirements: 3.5, 8.8, 9.1_

  - [x] 2.3 Implement `src/core/month.py` Month_Assigner
    - `assign_expense_month(fields, uploaded_at, tz, corrected_month) -> MonthAssignment` evaluating the cascade in exactly the design order: `CORRECTION`, `BILLING_PERIOD_END`, `PURCHASE_DATE_FOR_BILL`, `PURCHASE_DATE`, `UPLOAD_DATE`
    - Convert every source instant to `tz` before `strftime("%Y-%m")`; treat a date without a time component as midnight in `tz`
    - Record the selected `rule`, and reason `month_from_upload_date` on the fallback branch
    - `prev_month(month)` / `next_month(month)` computed arithmetically on the `YYYY-MM` string
    - _Requirements: 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 14.5_

  - [ ]* 2.4 Write property test for expense-month assignment
    - **Property 2: Expense_Month assignment is a total function**
    - `tests/properties/test_property_02_month_assignment.py`, target `core.month.assign_expense_month`
    - `# Feature: receipt-to-spreadsheet, Property 2: Expense_Month assignment is a total function`
    - `@settings(max_examples=100)`
    - **Validates: Requirements 5.1, 5.2, 5.3, 5.4, 5.5, 5.6, 5.7, 9.5**

- [x] 3. Duplicate keys, status transitions, corrections, confidence
  - [x] 3.1 Implement `src/core/dedupe.py`
    - `normalize_biller(name)`: trim, collapse internal whitespace, casefold
    - `duplicate_key(rec)` returning the (normalized biller, period start, period end, currency, amount_minor) tuple, `duplicate_key_hash(key)` as SHA-256 of a canonical join
    - `claim_outcome(existing_owner, candidate)` as the pure model of the conditional-claim decision, returning `CLAIMED` or `DUPLICATE_OF(bill_id)`
    - _Requirements: 2.1, 6.1, 6.3_

  - [x] 3.2 Implement `src/core/status.py` transition table
    - `ALLOWED: Mapping[Status, frozenset[Status]]` encoding exactly the state machine in design.md, including the `deleted → deleted` self-loop
    - `can_transition(current, target)`, `transition(rec, target, reason, actor)` returning a new record plus an Audit_Log entry; the only function permitted to change `status`
    - _Requirements: 15.1, 15.5, 19.2, 19.3, 22.1_

  - [x] 3.3 Add correction handling to `src/core/models.py`
    - `merge_corrections(machine, corrections)` so a corrected field always wins
    - `apply_correction(rec, field, value, actor, now)` returning the new record and the Audit_Log entry, and clearing the field from `low_confidence_fields`
    - Reject corrections to fields outside the set allowed by Requirement 14.1
    - _Requirements: 2.4, 4.4, 14.1, 14.2, 14.3, 14.7_

  - [x] 3.4 Implement `src/core/confidence.py`
    - `low_confidence_fields(confidences, threshold)` and `evaluate_status(rec, threshold)` setting `needs_review` when any stored score is below `0.80` and recording each offending field
    - `is_review_resolved(rec)` returning true exactly when a Correction exists for every recorded low-confidence field
    - _Requirements: 13.1, 13.4_

  - [ ]* 3.5 Write unit tests for the status transition table
    - Every drawn transition is allowed, a sample of undrawn transitions is rejected, `deleted → deleted` is a no-op, `transition` always emits an audit entry
    - _Requirements: 15.5, 19.2, 22.1_

- [x] 4. Aggregation engine
  - [x] 4.1 Implement `src/core/aggregate.py` one-pass totals fold
    - `is_included(rec)`, `aggregate(records, settings, today, period=ALL_MONTHS) -> AggregateSet`
    - Single iteration accumulating `category_subtotals[(month, currency, category)]`, `largest_bill`, `needs_review_count`, and the excluded side-lists; then `month_totals` as a fold of subtotals and `grand_totals` as a fold of month totals
    - Integer minor-unit arithmetic only; currency is part of every key
    - _Requirements: 9.1, 9.2, 9.3, 9.4, 9.5, 9.6, 13.2, 20.3_

  - [ ]* 4.2 Write property test for the totals fold
    - **Property 1: Totals are an exact integer fold**
    - `tests/properties/test_property_01_totals_fold.py`, target `core.aggregate.aggregate`
    - `# Feature: receipt-to-spreadsheet, Property 1: Totals are an exact integer fold`
    - **Validates: Requirements 9.1, 9.2, 9.3**

  - [ ]* 4.3 Write property test for per-currency separation
    - **Property 4: Currencies never mix**
    - `tests/properties/test_property_04_currency_separation.py`, aggregate over a generated set partitioned by currency
    - `# Feature: receipt-to-spreadsheet, Property 4: Currencies never mix`
    - **Validates: Requirements 9.4**

  - [x] 4.4 Add month-over-month deltas to `src/core/aggregate.py`
    - `CategoryDelta` with `delta_minor` and `pct` as `Decimal` quantized to one decimal place, the literal `"new"` when the preceding subtotal is 0 and the current is positive, `None` when both sides are 0
    - Compute a delta for every `(month, category, currency)` present in the month or its predecessor, absent subtotal treated as 0
    - Attach the `unusual_increase` Anomaly to `(month, category)` when `pct` exceeds `settings.increase_threshold_pct`
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5_

  - [ ]* 4.5 Write property test for category deltas
    - **Property 5: Category_Delta equals the difference of adjacent subtotals**
    - `tests/properties/test_property_05_category_delta.py`
    - `# Feature: receipt-to-spreadsheet, Property 5: Category_Delta equals the difference of adjacent subtotals`
    - **Validates: Requirements 10.1, 10.2, 10.3, 10.4, 10.5**

  - [ ]* 4.6 Write property test for suspected-duplicate exclusion
    - **Property 10: Suspected duplicates contribute zero**
    - `tests/properties/test_property_10_duplicates_zero.py`, target `core.dedupe` + `core.aggregate.aggregate`
    - `# Feature: receipt-to-spreadsheet, Property 10: Suspected duplicates contribute zero`
    - **Validates: Requirements 6.1, 6.2, 6.3, 6.6, 9.6**

  - [ ]* 4.7 Write property test for duplicate resolution
    - **Property 11: Duplicate resolution conserves value**
    - `tests/properties/test_property_11_duplicate_resolution.py`, target `core.status.transition` + `aggregate`
    - `# Feature: receipt-to-spreadsheet, Property 11: Duplicate resolution conserves value`
    - **Validates: Requirements 6.4, 6.5**

  - [ ]* 4.8 Write property test for month moves
    - **Property 6: A month move conserves the Grand_Total**
    - `tests/properties/test_property_06_month_move.py`, target `core.models.apply_correction` + `aggregate`
    - `# Feature: receipt-to-spreadsheet, Property 6: A month move conserves the Grand_Total`
    - **Validates: Requirements 14.4, 14.5, 14.6**

  - [ ]* 4.9 Write property test for deletion
    - **Property 7: Deletion subtracts exactly once and is idempotent**
    - `tests/properties/test_property_07_deletion.py`, target `core.status.transition` + `aggregate`
    - `# Feature: receipt-to-spreadsheet, Property 7: Deletion subtracts exactly once and is idempotent`
    - **Validates: Requirements 15.1, 15.2, 15.3, 15.5**

  - [ ]* 4.10 Write property test for repeated-delivery idempotence
    - **Property 9: Processing is idempotent under repeated delivery**
    - `tests/properties/test_property_09_idempotent_delivery.py`, target `core.dedupe.claim_outcome` + `aggregate`
    - `# Feature: receipt-to-spreadsheet, Property 9: Processing is idempotent under repeated delivery`
    - **Validates: Requirements 2.1, 2.2, 2.3**

- [x] 5. Checkpoint - aggregation core is green
  - Ensure all tests pass, ask the user if questions arise.

- [x] 6. Consolidated sheet rendering and parsing
  - [x] 6.1 Implement `sheet_rows` in `src/core/sheet.py`
    - `SheetRow` frozen dataclass with the nine columns of the header
    - `sheet_rows(records, agg)` emitting, per ascending Expense_Month: `DETAIL` (ascending category, date, `bill_id`), `CATEGORY_TOTAL` (ascending category, currency), `CATEGORY_DELTA` (same order, absolute change in `amount`, percentage in `note`), `MONTH_TOTAL` (ascending currency); then `GRAND_TOTAL` ascending currency; then `NEEDS_REVIEW`, then `SUSPECTED_DUPLICATE`, each ascending month then `bill_id`
    - `needs_review` records also appear as `DETAIL` rows with `status = needs_review`; suspected duplicates appear only in their trailing section
    - Explicit key tuples only, no locale collation
    - _Requirements: 6.6, 7.1, 7.2, 7.3, 7.4, 7.5, 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 10.6, 13.2_

  - [x] 6.2 Implement CSV render, parse, and cross-check in `src/core/sheet.py`
    - `render_consolidated_sheet(rows)` writing the literal header row, `\r\n` line endings, no trailing blank line, RFC 4180 quoting for fields containing `,`, `"`, or a line break, amounts via `money.format_minor` under each row's own currency
    - `parse_consolidated_sheet(text)` as the exact inverse, and `totals_from_detail_rows(rows)` recomputing totals from parsed `DETAIL` rows
    - _Requirements: 8.1, 8.8, 8.9, 8.10_

  - [ ]* 6.3 Write property test for the DETAIL partition
    - **Property 3: DETAIL rows partition the Included set**
    - `tests/properties/test_property_03_detail_partition.py`, target `core.sheet.sheet_rows`
    - `# Feature: receipt-to-spreadsheet, Property 3: DETAIL rows partition the Included set`
    - **Validates: Requirements 7.1, 7.2, 9.5, 9.6, 13.2**

  - [ ]* 6.4 Write property test for byte-stable ordering
    - **Property 12: Sheet output is order-independent and byte-stable**
    - `tests/properties/test_property_12_order_independent_bytes.py`, render over permuted input twice
    - `# Feature: receipt-to-spreadsheet, Property 12: Sheet output is order-independent and byte-stable`
    - **Validates: Requirements 8.2, 8.3, 8.4, 8.5, 8.6, 8.7, 8.10, 7.7**

  - [ ]* 6.5 Write property test for CSV round-tripping
    - **Property 13: Sheet serialization round-trips**
    - `tests/properties/test_property_13_csv_round_trip.py`, `render` ↔ `parse` plus `totals_from_detail_rows` equality against the `CATEGORY_TOTAL` / `MONTH_TOTAL` / `GRAND_TOTAL` rows in the file
    - `# Feature: receipt-to-spreadsheet, Property 13: Sheet serialization round-trips`
    - **Validates: Requirements 8.1, 8.8, 8.9, 9.2, 9.3**

  - [ ]* 6.6 Write property test for needs-review labelling
    - **Property 20: Needs-review records count and are labelled**
    - `tests/properties/test_property_20_needs_review.py`, target `core.confidence` + `aggregate` + `sheet_rows`
    - `# Feature: receipt-to-spreadsheet, Property 20: Needs-review records count and are labelled`
    - **Validates: Requirements 13.1, 13.2, 13.3, 13.4**

  - [ ]* 6.7 Write property test for correction precedence
    - **Property 8: Corrections win over machine values**
    - `tests/properties/test_property_08_corrections_win.py`, target `core.models.merge_corrections` + `aggregate` + `sheet_rows` over repeated reprocessing runs
    - `# Feature: receipt-to-spreadsheet, Property 8: Corrections win over machine values`
    - **Validates: Requirements 2.4, 4.4, 14.2, 14.3**

  - [ ]* 6.8 Write unit tests for sheet edge cases
    - Empty record set renders the header row plus a zero `GRAND_TOTAL` for the first Reporting_Currency; amount rendering for `JPY` and `KWD` rows in the same file; a biller containing `",\n` survives a render/parse cycle
    - _Requirements: 8.9, 16.4_

- [x] 7. Document interpretation and category parsing (pure)
  - [x] 7.1 Implement `src/core/extract_map.py`
    - `map_expense_document(doc, default_currency) -> ExtractedFields`, pure over a recorded `AnalyzeExpense` payload
    - Classify `document_type` as `bill` / `statement` / `receipt` from summary-field presence; alias `VENDOR_NAME`, `INVOICE_RECEIPT_ID`, `TOTAL`/`AMOUNT_DUE`, `SERVICE_START_DATE`/`SERVICE_END_DATE`
    - Parse money through `money.parse_to_minor`; missing currency → `default_currency` with currency confidence `0.0`; no monetary total → `needs_review` with reason `amount_not_found`; normalize every Textract confidence to 0.0–1.0
    - _Requirements: 3.1, 3.2, 3.3, 3.4, 3.5, 3.6, 3.7_

  - [ ]* 7.2 Write unit tests for Textract mapping from fixtures
    - Record five `AnalyzeExpense` JSON fixtures under `tests/fixtures/`: one bill, one statement, one receipt, one with no total, one with no currency; assert the mapped `ExtractedFields` for each
    - _Requirements: 3.2, 3.3, 3.4, 3.5, 3.6, 3.7_

  - [x] 7.3 Implement `src/core/categorize.py`
    - `build_category_prompt(fields, line_item_names)` producing the exact contract in design.md
    - `parse_category_response(raw) -> CategoryVerdict`: strip code fences, take the first balanced `{…}` span, `json.loads`; fall back to `Other` at confidence `0.0` with reason `not_json` / `missing_field` / `out_of_domain`; clamp confidence outside `[0.0, 1.0]` to `0.0`
    - _Requirements: 4.1, 4.2, 4.3_

  - [ ]* 7.4 Write property test for the category domain clamp
    - **Property 15: Stored Category is always in the domain**
    - `tests/properties/test_property_15_category_domain.py`, `parse_category_response` over arbitrary text, near-miss JSON, and out-of-domain labels
    - `# Feature: receipt-to-spreadsheet, Property 15: Stored Category is always in the domain`
    - **Validates: Requirements 4.1, 4.2, 4.3**

- [-] 8. Checkpoint - pure core complete, all in-memory properties green
  - Ensure all tests pass, ask the user if questions arise.

- [x] 9. AWS adapters
  - [x] 9.1 Implement `src/adapters/ddb.py` single-table repository
    - `BillRepository` over the `expenses` table: `put_bill`, `get_bill`, `query_user`, `query_month` (GSI1), `query_biller` (GSI2), `update_bill`, `append_audit` with a conditional put on the sort key
    - `claim_content_hash(user_id, hash, object_key)` and `claim_duplicate_key(user_id, dup_hash, bill_id)` as conditional `PutItem` calls returning claim-or-conflict
    - `increment_quota(user_id, month, limit=300)` as an atomic counter with `ConditionExpression count < limit`
    - `bump_pending_version(user_id)` and `claim_publish_slot(user_id, version)` with `ConditionExpression published_version < :v`
    - Write GSI1PK/GSI1SK/GSI2PK/GSI2SK only on Bill_Records so both indexes stay sparse
    - _Requirements: 2.1, 6.1, 7.8, 11.1, 14.7, 15.1, 21.1, 22.1_

  - [x] 9.2 Implement `src/adapters/objects.py` S3 access
    - `get_object_stream`, `get_range(key, 0, 12)` for magic-byte checks, `sha256_of_object`, `put_object`, `copy_object`, `delete_object`
    - `presign_put(user_id, ext)` pinning the key to `uploads/{user_id}/{ulid}{ext}`, 900-second expiry, `Content-Type` condition over the accepted set, `Content-Length` condition ≤ 10 MB
    - `presign_get(key)` single-object, 300-second expiry
    - _Requirements: 1.7, 15.6, 20.4, 20.6_

  - [x] 9.3 Implement `src/adapters/textract.py`
    - `analyze_expense(bucket, key) -> TextractExpenseDoc`, exactly one `AnalyzeExpense` call, no interpretation
    - Classify errors into retryable (`ThrottlingException`, `ProvisionedThroughputExceededException`, 5xx, timeouts) which re-raise, and non-retryable (`UnsupportedDocumentException`, `InvalidParameterException`, `DocumentTooLargeException`) which return a terminal failure reason
    - _Requirements: 3.1, 19.1, 19.2, 21.3_

  - [x] 9.4 Implement `src/adapters/bedrock.py`
    - `invoke_model(prompt, max_tokens, temperature) -> str` against `amazon.nova-lite-v1:0` at `temperature = 0`
    - Same retryable/non-retryable split; never log the raw response
    - _Requirements: 4.1, 12.1, 19.1, 20.7, 21.3_

  - [ ]* 9.5 Write moto-backed integration tests for the repository and object store
    - `tests/integration/test_ddb_adapter.py`: hash claim succeeds once and conflicts on the second call; duplicate-key claim likewise; quota counter refuses the 301st increment; audit append is not duplicated on replay; publish-slot claim rejects a stale version
    - `tests/integration/test_objects_adapter.py`: presigned PUT conditions include the pinned key prefix, content-type set, and 10 MB length cap; presigned GET is read-only and single-object
    - _Requirements: 2.1, 6.1, 7.8, 20.6, 21.1, 22.1_

- [x] 10. Pipeline handlers - the must-have path
  - [x] 10.1 Implement `src/obs/log_safe.py`
    - Structured JSON logging accepting only `bill_id`, `status`, `stage`, `duration_ms`, `error_code`, and an HMAC pseudonym of `user_id`; amounts, biller names, and raw identifiers are not accepted parameters
    - `emit_metric(name, value)` for uploads received, confirmed, needs-review, failed, suspected-duplicate, sheet regenerations, and per-stage duration
    - _Requirements: 20.7, 22.2, 22.3_

  - [x] 10.2 Implement `src/handlers/ingest_handler.py`
    - `ingest_object(key, size_bytes, content_type, uploaded_at, repo, objects) -> IngestOutcome` running the guards in design order: key-prefix parse, `> 10 MB` → `failed` / `object_too_large`, media type against the accepted set cross-checked with the first 12 magic bytes → `failed` / `unsupported_media_type`, SHA-256 hash, conditional hash claim (link the object key and stop on conflict), quota increment → `failed` / `quota_exceeded`
    - Create the Bill_Record at `processing`, append the audit entry, enqueue exactly one `extract-queue` message with `MessageDeduplicationId = content_hash`; no paid API call before every guard passes
    - `handle(event, ctx) -> BatchResponse` with partial-batch failure reporting
    - _Requirements: 1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 2.1, 2.2, 2.3, 21.2_

  - [x] 10.3 Implement `src/handlers/extract_handler.py`
    - Call `adapters.textract.analyze_expense`, map with `core.extract_map.map_expense_document`, merge stored corrections, evaluate confidence, write Extracted_Fields plus per-field confidences, enqueue `categorize-queue`
    - Set `ChangeMessageVisibility` to `2 ** attempt` seconds on failure and persist `attempts` on the record
    - _Requirements: 2.4, 3.1, 3.7, 3.8, 13.1, 19.1, 19.6_

  - [x] 10.4 Implement `src/handlers/categorize_handler.py`
    - Skip the Bedrock call entirely when a Category correction exists; otherwise one `invoke_model` call, `parse_category_response`, store category and confidence
    - Run `core.month.assign_expense_month`, store `expense_month` and `month_rule`, then conditionally claim `DUP#{dup_hash}`; on conflict set `suspected_duplicate` with `duplicate_of` and the `suspected_duplicate` flag
    - Stamp `late_arrival` when a `CLOSEOUT#{month}` marker already exists; bump `pending_version` and enqueue the FIFO `publish-queue` message keyed by `user_id`
    - _Requirements: 4.1, 4.4, 4.5, 5.8, 6.1, 13.1, 18.5, 21.3_

  - [x] 10.5 Implement `src/handlers/publish_handler.py`
    - `publish(user_id, repo, objects, clock) -> PublishOutcome`: read `SHEET` for `pending_version`, read the user's records, run `aggregate` and `sheet_rows` / `render_consolidated_sheet`, claim the publish slot with the monotonic conditional write, write `sheets/{user_id}/.tmp/expenses-{v}.csv`, `CopyObject` onto `sheets/{user_id}/expenses.csv`, delete the temp key
    - A stale version exits before any S3 write; any throw leaves the published sheet untouched
    - _Requirements: 7.1, 7.6, 7.7, 7.8, 14.8, 15.3, 18.4_

  - [ ]* 10.6 Write moto-backed integration tests for the ingestion guards
    - `tests/integration/test_ingest_guards.py`: oversized object, unsupported media type with a spoofed `Content-Type`, and quota exhaustion each end `failed` with the right reason and make **zero** calls on the fake Textract adapter
    - _Requirements: 1.3, 1.4, 1.5, 21.1, 21.2_

  - [ ]* 10.7 Write moto-backed integration test for the hash-claim race
    - `tests/integration/test_hash_claim_race.py`: two ingests of identical bytes yield one Bill_Record with two linked object keys and no change to any total
    - _Requirements: 2.1, 2.2, 2.3_

  - [ ]* 10.8 Write moto-backed integration test for the publish path
    - `tests/integration/test_publish_path.py`: temp key written, published key replaced, temp key deleted; a stale-version run performs no S3 write at all; a throw mid-publish leaves the previous `expenses.csv` readable
    - _Requirements: 7.6, 7.7, 7.8, 19.5_

  - [ ]* 10.9 Write property test for pipeline survival under injected failure
    - **Property 17: No Bill_Record is ever lost**
    - `tests/properties/test_property_17_survival.py`: moto-backed repository plus fake Textract/Bedrock adapters, Hypothesis choosing which step throws and on which attempt; assert terminal Status membership, transition-table legality, replay equality after a partial write, and readability of the previously published sheet
    - `# Feature: receipt-to-spreadsheet, Property 17: No Bill_Record is ever lost`
    - `@settings(max_examples=100)`
    - **Validates: Requirements 19.1, 19.2, 19.3, 19.5, 19.6, 7.8**

- [x] 11. API service
  - [x] 11.1 Implement `src/handlers/api_handler.py` routing and presign
    - Route table dispatch, `user_id` read only from the validated JWT `sub` claim and never from a path, query, or body parameter
    - `POST /uploads/presign` returning the presigned PUT; `GET /settings`, `PUT /settings`
    - _Requirements: 1.7, 20.1, 20.2, 20.6_

  - [x] 11.2 Implement the bill routes
    - `GET /bills`, `GET /bills/{bill_id}`, `PATCH /bills/{bill_id}` (correction + Expense_Month recompute or retention), `DELETE /bills/{bill_id}` (soft delete, idempotent), `DELETE /bills/{bill_id}/object`, `POST /bills/{bill_id}/resolve-duplicate`, `POST /bills/{bill_id}/reprocess`, `GET /bills/{bill_id}/audit`
    - Every mutating route appends to the Audit_Log and bumps `pending_version`; a record not owned by the caller returns 404 with an empty body
    - _Requirements: 6.4, 6.5, 13.4, 14.1, 14.4, 14.5, 14.7, 14.8, 15.1, 15.4, 15.5, 15.6, 19.4, 20.2, 22.6_

  - [x] 11.3 Implement the totals and sheet routes
    - `GET /totals` returning Month_Total, Category_Subtotal set, Category_Delta set, Grand_Total, and the needs-review count
    - `GET /sheet` returning a presigned GET of the published `expenses.csv`
    - _Requirements: 13.3, 16.5, 19.3_

  - [ ]* 11.4 Write the authorization test matrix
    - **Property 19: Cross-user access returns nothing**
    - `tests/integration/test_property_19_authorization.py`: two synthetic JWT claim sets across every route (~26 cases), asserting 404 with no owned content and that no total for one user includes another user's record
    - `# Feature: receipt-to-spreadsheet, Property 19: Cross-user access returns nothing`
    - Example-based matrix rather than generated input, per design.md - the interesting variation is the finite route list
    - **Validates: Requirements 20.1, 20.2, 20.3**

  - [ ]* 11.5 Write moto-backed integration tests for failure and reprocess flows
    - `tests/integration/test_failure_flows.py`: three throws move the record to `failed` and the message to the DLQ; `POST /bills/{id}/reprocess` resets `attempts`, sets `processing`, and enqueues exactly one new extraction message
    - _Requirements: 19.2, 19.3, 19.4_

- [x] 12. Infrastructure as code (SAM)
  - [x] 12.1 Write `template.yaml` resources
    - Six Lambdas on Python 3.12 / arm64, the `expenses` table with GSI1 and GSI2 on-demand with PITR, uploads and sheets buckets, the four SQS queues with `maxReceiveCount = 3` and their DLQs, the FIFO publish queue, HTTP API v2 with the Cognito JWT authorizer, the Cognito user pool and hosted UI, CloudFront + OAC over the private web bucket
    - Reserved concurrency 5 / 3 / 3 / 2 on the pipeline Lambdas and 10 on the API; S3 `ObjectCreated:*` notification on `uploads/` into `ingest-queue`
    - _Requirements: 19.1, 19.2, 20.1, 21.1_

  - [x] 12.2 Configure security, lifecycle, and alarms in `template.yaml`
    - Block Public Access fully on both buckets, SSE-S3 default encryption, bucket policies denying `s3:*` when `aws:SecureTransport` is false
    - Six per-handler IAM roles with no wildcard resource; Bedrock policy naming exactly the one Nova Lite model ARN; S3 policies scoped to `uploads/{user_id}/*` and `sheets/{user_id}/*`; DynamoDB `LeadingKeys` condition
    - Lifecycle rules: `uploads/` → Standard-IA at 90 days, `sheets/*/.tmp/` expiry at 1 day, incomplete multipart abort at 7 days; 14-day log retention
    - AWS Budgets monthly budget at 20 USD with 80%/100% actual notifications, CloudWatch alarms for DLQ depth > 0 and stuck-`processing` count > 0
    - _Requirements: 20.4, 20.5, 21.5, 21.6, 22.4, 22.5_

  - [ ]* 12.3 Write template security assertion tests
    - `tests/integration/test_template_security.py` over the synthesized template: both buckets have Block Public Access fully enabled, default encryption on, and an `aws:SecureTransport: false` deny statement; no Lambda role policy contains `Resource: "*"`; the Bedrock policy names exactly one model ARN; no unauthenticated API route exists
    - _Requirements: 20.1, 20.4, 20.5_

  - [ ]* 12.4 Write template configuration assertion tests
    - `tests/integration/test_template_config.py`: every pipeline Lambda has reserved concurrency and a DLQ; the publish queue is FIFO; lifecycle rules exist for the 90-day transition and the 1-day `.tmp/` expiry; the 20 USD budget exists; DLQ-depth and stuck-`processing` alarms exist
    - _Requirements: 19.2, 21.1, 21.5, 21.6, 22.4, 22.5_

  - [ ]* 12.5 Write the `log_safe` lint test
    - `tests/test_log_safe_lint.py` greps `src/` for direct `logger.*(f"…")` interpolation and fails on any logging call outside the helper
    - _Requirements: 20.7_

- [x] 13. Web front end - must-have slice
  - [x] 13.1 Build the page shell, auth, upload, and totals panel
    - Vite 5 project under `web/` with vanilla ES modules and `amazon-cognito-identity-js` for the hosted-UI redirect flow
    - Upload control posting to the presigned URL, totals panel showing Month_Total and the Category_Subtotal breakdown above the list, the bill table
    - _Requirements: 17.1, 17.2_

  - [x] 13.2 Build the mutation and download controls
    - Correction form, delete, resolve-duplicate, and a download button that fetches the Consolidated_Sheet
    - _Requirements: 17.6, 17.7_

  - [x] 13.3 Build status, review filter, and delta display
    - Live `processing` status per row, needs-review count with a filter toggle, per-category delta with percentage change
    - _Requirements: 17.4, 17.5, 17.8_

- [x] 14. Checkpoint - minimum submittable build complete
  - The must-have path runs end to end: upload → Textract → Bedrock category → DynamoDB → `expenses.csv` with per-month and grand totals → download
  - Ensure all tests pass, ask the user if questions arise.

- [x] 15. Recurring billers and anomaly flags
  - [x] 15.1 Implement `recurring_billers` in `src/core/aggregate.py`
    - `RecurringStats` with sorted `months_present`, the three `window_months`, `mean_minor_by_currency` by integer division, `latest_day_of_month`, `is_recurring`
    - `is_recurring` when at least 2 of the 3 window months are present; `missing_expected_bill` when recurring, absent from the current month, and `today.day > latest_day_of_month`; `unusual_increase` on a record exceeding the window mean by more than the Increase_Threshold, in integer arithmetic
    - Derive everything from sorted accumulators so upload order cannot reach the result
    - _Requirements: 11.1, 11.2, 11.3, 11.4_

  - [ ]* 15.2 Write property test for recurring detection
    - **Property 14: Recurring detection is order-independent**
    - `tests/properties/test_property_14_recurring_order.py`, target `core.aggregate.recurring_billers` over permuted input
    - `# Feature: receipt-to-spreadsheet, Property 14: Recurring detection is order-independent`
    - **Validates: Requirements 11.1, 11.2, 11.3, 11.4**

  - [x] 15.3 Surface anomalies through the sheet, API, and page
    - Include the Anomaly set in `AggregateSet` consumers: `GET /totals` and a new `GET /anomalies?period=` route, and the anomaly list on the page
    - _Requirements: 11.5, 17.9_

  - [ ]* 15.4 Write unit tests for anomaly boundaries
    - `missing_expected_bill` on the day before, the day of, and the day after `latest_day_of_month`; a biller present in exactly 1 and exactly 2 window months; a record at exactly the threshold multiple of the window mean
    - _Requirements: 11.1, 11.2, 11.3_

- [x] 16. Plain-language monthly summary
  - [x] 16.1 Implement `src/core/summary.py`
    - `MonthView` slice builder, `build_summary_prompt(month, view)` supplying only pre-rendered figure strings with a 120-word instruction
    - `allowed_figures(view)` as the whitelist of every numeric token the system computed for the month plus bare integers 0–100 and the month/year digits
    - `find_unauthorized_figures(text, allowed)` extracting numeric tokens by regex, tolerating thousands separators and currency symbols, normalizing to a canonical form
    - `render_template_summary(month, view)` as the pure, always-succeeding fallback
    - _Requirements: 12.2, 12.3, 12.4, 12.5, 12.6_

  - [ ]* 16.2 Write property test for the summary figure guard
    - **Property 16: The summary never states a number the system did not compute**
    - `tests/properties/test_property_16_summary_figures.py`, target `core.summary.find_unauthorized_figures` + `render_template_summary` over arbitrary model text
    - `# Feature: receipt-to-spreadsheet, Property 16: The summary never states a number the system did not compute`
    - **Validates: Requirements 12.4, 12.5, 12.6**

  - [x] 16.3 Wire the Summary_Writer into `src/handlers/publish_handler.py`
    - One Bedrock call per month per run, skipped when the `MonthView` hash equals the hash stored on the previous run; publish `summary-<YYYY-MM>.txt` alongside the sheet
    - Discard unauthorized text in favour of the template with reason `summary_figure_not_in_aggregate`; a model error takes the template with reason `summary_model_unavailable`
    - _Requirements: 12.1, 12.5, 12.6, 21.4_

- [x] 17. Monthly close-out email
  - [x] 17.1 Implement `src/core/closeout.py`
    - `due_users(settings, now_utc)` selecting users for whom local time is 09:00 on the 2nd of the month; `build_closeout(view, summary_text, sheet_url)` producing the message with Month_Total per currency, category breakdown, deltas, needs-review count, every Anomaly_Flag, the summary text, and the sheet link
    - Skip a month with no Included Bill_Record; emit a `revised prior month` section when the month carries `late_arrival` records
    - _Requirements: 18.1, 18.2, 18.3, 18.5, 18.6_

  - [ ]* 17.2 Write unit tests for close-out selection and content
    - `due_users` across a DST boundary and across the date line; skip for a month with no Included records; `late_arrival` stamping produces the `revised prior month` section
    - _Requirements: 18.1, 18.5, 18.6_

  - [x] 17.3 Implement `src/handlers/closeout_handler.py` and `src/adapters/mailer.py`
    - Hourly EventBridge Scheduler rule and SES verified identity added to `template.yaml`; conditional write of the `CLOSEOUT#{month}` marker for exactly-once send; the stuck-`processing` sweep metric emitted from the same handler
    - _Requirements: 18.1, 22.5_

  - [ ]* 17.4 Write moto-backed integration test for the close-out send
    - `tests/integration/test_closeout.py`: one send per user per month even when the schedule double-fires, and no send for a month with no Included records
    - _Requirements: 18.1, 18.6_

- [x] 18. Reporting-period selection
  - [x] 18.1 Implement `src/core/period.py`
    - `parse_period(raw, current_month)` accepting a single `YYYY-MM`, an inclusive start/end pair, or `all`; raising `InvalidReportingPeriod` when start > end; defaulting to the current month when absent
    - `restrict(records, period)` filtering by `expense_month` before aggregation, with left-edge deltas comparing only inside the restriction
    - _Requirements: 16.1, 16.2, 16.3, 16.6_

  - [ ]* 18.2 Write property test for period restriction
    - **Property 18: Reporting_Period restriction is exact**
    - `tests/properties/test_property_18_period_restriction.py`, target `core.period.parse_period` + `aggregate(period=…)`
    - `# Feature: receipt-to-spreadsheet, Property 18: Reporting_Period restriction is exact`
    - **Validates: Requirements 16.1, 16.2, 16.3, 16.4, 16.5, 16.6**

  - [x] 18.3 Add period support to the API routes
    - `period` query parameter on `/bills`, `/totals`, `/anomalies`, `/sheet`; a narrower period renders the CSV on the fly from restricted records, `all` returns the presigned published object; start > end returns HTTP 400 `invalid_reporting_period`; an empty period returns the header plus a zero `GRAND_TOTAL` for the first Reporting_Currency
    - _Requirements: 16.2, 16.3, 16.4, 16.5, 16.6_

  - [x] 18.4 Add the period selector to the page
    - Single month, month range, and all-months selector driving the totals panel, delta display, anomaly list, and download
    - _Requirements: 17.3, 17.7_

- [x] 19. Checkpoint - full feature set green
  - Ensure all tests pass, ask the user if questions arise.

- [ ] 20. Optional extras beyond the must-have path
  - [~] 20.1 [Optional] Implement the XLSX workbook writer
    - `src/core/workbook.py` consuming the same `sheet_rows` output, one summary tab plus one detail tab per Expense_Month; published next to `expenses.csv` by `publish_handler`
    - _Requirements: 7.9_

  - [ ]* 20.2 [Optional] Write unit tests for the XLSX writer
    - Tab set matches the Expense_Month set; the summary tab totals equal the `MONTH_TOTAL` and `GRAND_TOTAL` rows of the CSV
    - _Requirements: 7.9_

  - [~] 20.3 [Optional] Implement the mid-month progress note
    - Reuse `build_closeout` with a `due_mid_month` predicate at 09:00 on the 15th, reporting Month_Total to date and the category breakdown to date, with no additional model call
    - _Requirements: 18.7_

## Cut line - minimum submittable build for the AWS challenge

**Tasks 1 through 14 are the submittable build.** They deliver exactly the must-have path from requirements.md: bills land in S3, each one is read by Textract, categorized by Bedrock, filed into one Expense_Month, stored in DynamoDB, and rolled into a single `expenses.csv` carrying per-category subtotals, a total per month, and a grand total per currency, downloadable from the page. Duplicate suppression, needs-review labelling, corrections, deletion, idempotency, per-user isolation, and the cost guardrails are all inside this cut because the design makes them structural rather than optional.

If time runs short, cut from the bottom in this order:

| Cut order | Tasks | What is lost |
|---|---|---|
| 1st | 20.1–20.3 | Both **[Optional]** items: XLSX workbook, mid-month note |
| 2nd | 18.1–18.4 | Reporting-period selector; the sheet still shows every month with totals |
| 3rd | 17.1–17.4 | Monthly close-out email; the sheet and page still carry every number |
| 4th | 16.1–16.3 | Prose summary; totals are unaffected because Bedrock never produced a number |
| 5th | 15.1–15.4 | Recurring-biller detection and the Requirement 11 anomaly flags; `unusual_increase` from category deltas (task 4.4) survives because the sheet layout needs `CATEGORY_DELTA` rows |

Do not cut into tasks 1–14. Within them, the optional `*` sub-tasks can be skipped for speed, but 4.2, 6.4, and 6.5 (Properties 1, 12, 13) are the three that protect the deliverable itself - the totals adding up and the CSV being stable and parseable - so skip those last.

## Notes

- Sub-tasks marked with `*` are test tasks and can be skipped for a faster MVP. Tasks prefixed `[Optional]` are the two items requirements.md marks **[Optional]** and are outside the must-have path.
- `core` is built and property-tested through task 8 before any AWS SDK call exists in the repo, matching the module boundary rule in design.md: if a line of code decides about money, ordering, months, or duplicates, it belongs in `core`.
- Every property test carries the design's tag comment, `# Feature: receipt-to-spreadsheet, Property N: <title>`, and runs at least 100 Hypothesis examples. One test per property, 20 properties: Properties 1–16, 18, and 20 are pure in-memory tests; Property 17 is a Hypothesis-driven fault-injection test over a moto-backed harness (10.9); Property 19 is an enumerated route matrix (11.4) because its input space is a finite route list, not a generated one.
- Requirements 22.2–22.3 (metric emission) are implemented in 10.1 and verified by a CloudWatch dashboard review rather than an automated test, per design.md.
- Checkpoints at 5, 8, 14, and 19 are the natural stopping points; 14 is the one that matters for submission.

## Task Dependency Graph

```mermaid
flowchart LR
    subgraph W0["Wave 0 - scaffold"]
        T11["1.1"]
    end
    subgraph W1["Wave 1"]
        T12["1.2 models"]
        T21["2.1 money"]
    end
    subgraph W2["Wave 2 - core primitives"]
        T13["1.3 strategies"]
        T22["2.2*"]
        T23["2.3 month"]
        T31["3.1 dedupe"]
        T32["3.2 status"]
    end
    subgraph W3["Wave 3"]
        T24["2.4* P2"]
        T33["3.3 corrections"]
        T34["3.4 confidence"]
        T35["3.5*"]
        T71["7.1 extract_map"]
        T73["7.3 categorize"]
    end
    subgraph W4["Wave 4"]
        T41["4.1 aggregate"]
        T72["7.2*"]
        T74["7.4* P15"]
    end
    subgraph W5["Wave 5"]
        T42["4.2* P1"]
        T43["4.3* P4"]
        T44["4.4 deltas"]
    end
    subgraph W6["Wave 6"]
        T45["4.5* P5"]
        T46["4.6* P10"]
        T47["4.7* P11"]
        T48["4.8* P6"]
        T49["4.9* P7"]
        T410["4.10* P9"]
        T61["6.1 sheet_rows"]
    end
    subgraph W7["Wave 7 - adapters"]
        T62["6.2 render/parse"]
        T91["9.1 ddb"]
        T92["9.2 objects"]
        T93["9.3 textract"]
        T94["9.4 bedrock"]
    end
    subgraph W8["Wave 8"]
        T63["6.3* P3"]
        T64["6.4* P12"]
        T65["6.5* P13"]
        T66["6.6* P20"]
        T67["6.7* P8"]
        T68["6.8*"]
        T95["9.5*"]
        T101["10.1 log_safe"]
    end
    subgraph W9["Wave 9 - handlers"]
        T102["10.2 ingest"]
        T103["10.3 extract"]
        T104["10.4 categorize"]
        T105["10.5 publish"]
    end
    subgraph W10["Wave 10"]
        T106["10.6*"]
        T107["10.7*"]
        T108["10.8*"]
        T109["10.9* P17"]
        T111["11.1 api shell"]
    end
    subgraph W11["Wave 11"]
        T112["11.2 bill routes"]
        T113["11.3 totals/sheet"]
    end
    subgraph W12["Wave 12"]
        T114["11.4* P19"]
        T115["11.5*"]
        T121["12.1 template"]
    end
    subgraph W13["Wave 13"]
        T122["12.2 security/IaC"]
        T131["13.1 page shell"]
    end
    subgraph W14["Wave 14"]
        T123["12.3*"]
        T124["12.4*"]
        T125["12.5*"]
        T132["13.2 controls"]
    end
    subgraph W15["Wave 15 - post-MVP starts"]
        T133["13.3 status/filter"]
        T151["15.1 recurring"]
        T161["16.1 summary core"]
        T171["17.1 closeout core"]
        T181["18.1 period"]
    end
    subgraph W16["Wave 16"]
        T152["15.2* P14"]
        T153["15.3 anomaly wiring"]
        T154["15.4*"]
        T162["16.2* P16"]
        T172["17.2*"]
        T182["18.2* P18"]
    end
    subgraph W17["Wave 17"]
        T163["16.3 summary wiring"]
        T173["17.3 closeout handler"]
        T183["18.3 api period"]
    end
    subgraph W18["Wave 18"]
        T174["17.4*"]
        T184["18.4 period selector"]
    end
    subgraph W19["Wave 19 - optional"]
        T201["20.1 XLSX"]
        T203["20.3 mid-month"]
    end
    subgraph W20["Wave 20"]
        T202["20.2*"]
    end

    W0 --> W1 --> W2 --> W3 --> W4 --> W5 --> W6 --> W7 --> W8 --> W9 --> W10 --> W11 --> W12 --> W13 --> W14 --> W15 --> W16 --> W17 --> W18 --> W19 --> W20
```

Tasks drawn inside the same wave are independent and can run in parallel; a wave is blocked until every task in the preceding waves is done. No two tasks in one wave write the same file. The same graph in machine-readable form:

```json
{
  "waves": [
    { "id": 0, "tasks": ["1.1"] },
    { "id": 1, "tasks": ["1.2", "2.1"] },
    { "id": 2, "tasks": ["1.3", "2.2", "2.3", "3.1", "3.2"] },
    { "id": 3, "tasks": ["2.4", "3.3", "3.4", "3.5", "7.1", "7.3"] },
    { "id": 4, "tasks": ["4.1", "7.2", "7.4"] },
    { "id": 5, "tasks": ["4.2", "4.3", "4.4"] },
    { "id": 6, "tasks": ["4.5", "4.6", "4.7", "4.8", "4.9", "4.10", "6.1"] },
    { "id": 7, "tasks": ["6.2", "9.1", "9.2", "9.3", "9.4"] },
    { "id": 8, "tasks": ["6.3", "6.4", "6.5", "6.6", "6.7", "6.8", "9.5", "10.1"] },
    { "id": 9, "tasks": ["10.2", "10.3", "10.4", "10.5"] },
    { "id": 10, "tasks": ["10.6", "10.7", "10.8", "10.9", "11.1"] },
    { "id": 11, "tasks": ["11.2", "11.3"] },
    { "id": 12, "tasks": ["11.4", "11.5", "12.1"] },
    { "id": 13, "tasks": ["12.2", "13.1"] },
    { "id": 14, "tasks": ["12.3", "12.4", "12.5", "13.2"] },
    { "id": 15, "tasks": ["13.3", "15.1", "16.1", "17.1", "18.1"] },
    { "id": 16, "tasks": ["15.2", "15.3", "15.4", "16.2", "17.2", "18.2"] },
    { "id": 17, "tasks": ["16.3", "17.3", "18.3"] },
    { "id": 18, "tasks": ["17.4", "18.4"] },
    { "id": 19, "tasks": ["20.1", "20.3"] },
    { "id": 20, "tasks": ["20.2"] }
  ]
}
```
