# BillPile — Receipt & Bill to Spreadsheet

Turn a pile of bills and receipts into one clean, trustworthy spreadsheet. Upload a photo or PDF of each bill; BillPile reads it, files it under the right month with a category, and regenerates a single consolidated CSV with per-category subtotals, monthly totals, and a grand total per currency — plus a plain-language monthly summary and a month-end close-out email.

A core principle: **every number is computed in code, never by a model.** Amazon Bedrock only assigns a category (from a fixed list) and writes prose over figures the system already computed.

> Status: application code and infrastructure are complete and tested locally. Nothing is deployed to AWS yet — deployment is an explicit, separate step (see [Deployment](#deployment)).

---

## Contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [How it works (the pipeline)](#how-it-works-the-pipeline)
- [Design principles](#design-principles)
- [Getting started (local)](#getting-started-local)
- [Running the tests](#running-the-tests)
- [Running the web UI](#running-the-web-ui)
- [Deployment](#deployment)
- [Configuration](#configuration)
- [API reference](#api-reference)
- [Security & privacy](#security--privacy)
- [Cost controls](#cost-controls)

---

## What it does

- **Automatic ingestion** — drop a bill into S3 (via a presigned upload) and processing starts on its own.
- **Field extraction** — Amazon Textract reads biller, dates, billing period, and amounts.
- **Categorization** — Amazon Bedrock (Nova Lite) assigns one category from a fixed 15-member domain.
- **Month assignment** — each bill lands in exactly one expense month via a deterministic rule cascade (billing-period end → purchase date → upload date), evaluated in the user's time zone.
- **Consolidated sheet** — one `expenses.csv` per user with detail rows, per-category subtotals, month-over-month deltas, monthly totals, and a grand total per currency. Deterministic, byte-stable ordering (RFC 4180).
- **Duplicate protection** — a bill uploaded twice is flagged and excluded from totals so a monthly total is never silently inflated.
- **Recurring-bill awareness** — detects regular billers and flags a missing expected bill or an unusually large one.
- **Plain-language summary** — a short prose summary per month, with a hard guard that discards any figure the system did not compute.
- **Monthly close-out email** — a wrap-up emailed shortly after each month ends, in the user's time zone.
- **Corrections & review** — low-confidence readings are surfaced for review; corrections always win and trigger a recompute.
- **Reporting periods** — view or download a single month, an inclusive range, or all months.

All monetary values are stored as integer minor units (e.g. paise, cents) with an ISO 4217 currency code — no floating point anywhere in the money path.

---

## Architecture

A serverless, event-driven pipeline on AWS.

```mermaid
flowchart LR
    U[Upload bill] -->|presigned PUT| S3U[(S3 uploads)]
    S3U -->|ObjectCreated| Q1[SQS ingest]
    Q1 --> L1[Ingest Lambda\nhash · quota · media check]
    L1 --> Q2[SQS extract]
    Q2 --> L2[Extract Lambda] --> TX[Amazon Textract]
    L2 --> Q3[SQS categorize]
    Q3 --> L3[Categorize Lambda\n+ month + duplicate] --> BR1[Amazon Bedrock]
    L3 --> Q4[SQS publish · FIFO]
    Q4 --> L4[Publish Lambda\nrecompute totals]
    L4 --> BR2[Amazon Bedrock\nsummary]
    L4 --> S3S[(S3 expenses.csv)]
    DDB[(DynamoDB\nsingle table)] <--> L1 & L3 & L4
    EB[EventBridge Scheduler\nhourly] --> L5[Close-out Lambda] --> SES[Amazon SES]
    subgraph Front end
      CF[CloudFront + S3 SPA] --> API[API Gateway v2 + Cognito JWT]
    end
    API --> S3U
    API --> DDB
    API --> S3S
```

**AWS services:** S3, SQS (four queues + DLQs; FIFO publish queue), Lambda (six functions), Textract, Bedrock (Nova Lite), DynamoDB (single table, two GSIs), API Gateway HTTP API v2, Cognito, EventBridge Scheduler, SES, CloudFront + Origin Access Control.

---

## Repository layout

```
.
├── src/
│   ├── core/         Pure Python — no boto3, 100% unit/property tested
│   │   ├── models.py       frozen dataclasses, enums, corrections
│   │   ├── money.py        ISO 4217 minor units, integer arithmetic
│   │   ├── month.py        expense-month rule cascade
│   │   ├── dedupe.py       biller normalization, duplicate keys
│   │   ├── status.py       status state machine + audit entries
│   │   ├── confidence.py   needs-review evaluation
│   │   ├── aggregate.py    totals, deltas, recurring/anomaly detection
│   │   ├── sheet.py        CSV render/parse (RFC 4180, byte-stable)
│   │   ├── extract_map.py  Textract payload → fields (pure)
│   │   ├── categorize.py   Bedrock prompt + response clamp
│   │   ├── summary.py      summary prompt, figure guard, template fallback
│   │   ├── period.py       reporting-period parser
│   │   └── closeout.py     close-out selection + message builder
│   ├── adapters/     Thin AWS wrappers (boto3), moto-tested
│   │   ├── ddb.py          DynamoDB single-table repository
│   │   ├── objects.py      S3 get/put/copy/presign + ULID
│   │   ├── textract.py     AnalyzeExpense
│   │   ├── bedrock.py      InvokeModel (Nova Lite)
│   │   └── mailer.py       SES send
│   ├── handlers/     Lambda entry points (orchestration only)
│   │   ├── ingest_handler.py
│   │   ├── extract_handler.py
│   │   ├── categorize_handler.py
│   │   ├── publish_handler.py
│   │   ├── api_handler.py
│   │   └── closeout_handler.py
│   └── obs/
│       └── log_safe.py     privacy-safe logging + EMF metrics
├── web/              Vite 5 single-page app (vanilla ES modules)
├── tests/            pytest + hypothesis + moto
├── template.yaml     AWS SAM infrastructure
├── pyproject.toml    Python tooling and pins
└── README.md
```

**Module-boundary rule:** nothing under `src/core/` may import `boto3` or `botocore`. This is enforced by a test (`tests/test_import_boundary.py`), so all decision logic stays pure and fast to test.

---

## How it works (the pipeline)

1. **Upload** — the web app requests a presigned S3 POST scoped to `uploads/{user_id}/…` and uploads the file directly to S3.
2. **Ingest** — an S3 `ObjectCreated` event (via SQS) triggers the ingest Lambda, which runs cheap guards *before any paid API call*: key-prefix check, size limit (10 MB), media-type check against magic bytes, SHA-256 content hash (idempotency), and a monthly upload quota.
3. **Extract** — Textract `AnalyzeExpense` reads the document; a pure mapper turns the payload into fields and per-field confidences.
4. **Categorize** — one Bedrock call assigns a category (clamped to the domain), the month is assigned, and a duplicate check runs.
5. **Publish** — the publish Lambda recomputes all totals, renders the CSV, and atomically replaces `expenses.csv` (temp key → single copy) under a monotonic version guard. It then writes a per-month summary.
6. **Close-out** — an hourly EventBridge schedule emails each user their monthly wrap-up when it's 09:00 on the 2nd in their time zone (exactly-once via a per-month marker).

---

## Design principles

- **Numbers come from code, never the model.** Bedrock labels and narrates; every total is integer arithmetic in `core`.
- **Recompute, don't patch.** Every change triggers a full recompute of the user's totals — cheap at this scale, and it eliminates drift bugs.
- **Pure core, AWS at the edges.** Decision logic is a pure `core` package; AWS lives only in `adapters` and `handlers`.
- **Structural safety.** Cross-user access is impossible because `user_id` always comes from the validated JWT `sub` claim, never a request parameter. Idempotency and duplicate detection are atomic conditional writes, not read-then-write races.

---

## Getting started (local)

Prerequisites:
- Python 3.12
- Node.js 18+ (for the web app)
- (Optional) AWS SAM CLI and Docker, for build/deploy

Set up the Python environment:

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"   # or: pip install pytest hypothesis moto pytest-cov boto3 ruff
```

---

## Running the tests

```bash
python -m pytest -q          # unit + property + moto-backed integration tests
ruff check .                 # lint
```

Tests never touch a real AWS account — AWS calls are mocked with `moto` and in-memory fakes. The import-boundary test guarantees `src/core` stays free of AWS SDK imports.

---

## Running the web UI

```bash
cd web
npm install
cp .env.example .env         # fill in real values after deploying (see below)
npm run dev                  # http://localhost:5173
```

Without a deployed backend the app renders the sign-in screen but cannot complete auth or load data. After deploying, put the stack outputs into `web/.env` and run `npm run build`.

---

## Deployment

> Deploying creates real, billable AWS resources. Review the template and parameters first.

Prerequisites:
- AWS credentials configured (`aws configure` or SSO) for a region where Bedrock Nova Lite is available.
- **Bedrock model access** granted for `amazon.nova-lite-v1:0` in the Bedrock console.
- **SES**: in a sandbox account, both sender and recipient addresses must be verified identities.

Build and deploy:

```bash
sam build
sam deploy --guided
```

The guided deploy prompts for parameters (below). On success it outputs the API URL, bucket names, table name, Cognito ids, and the CloudFront domain — copy the relevant ones into `web/.env`, run `npm run build`, and upload `web/dist/` to the web bucket.

Validate the template without deploying:

```bash
sam validate --lint
```

---

## Configuration

**SAM template parameters** (`template.yaml`):

| Parameter | Purpose |
|---|---|
| `AppName` / `Environment` | Resource naming prefix |
| `BedrockModelId` | Defaults to `amazon.nova-lite-v1:0` |
| `LogHmacSecret` | Secret used to pseudonymize `user_id` in logs |
| `DefaultCurrency` | Fallback reporting currency (default `INR`) |
| `NotificationEmail` | Recipient for budget/alarm notifications |
| `CognitoCallbackURL` / `CognitoLogoutURL` | Hosted-UI OAuth URLs |
| `MonthlyBudgetLimitUsd` | Monthly cost budget (default 20 USD) |

**Web app env vars** (`web/.env`): `VITE_API_URL`, `VITE_USER_POOL_ID`, `VITE_CLIENT_ID`, `VITE_COGNITO_DOMAIN`, `VITE_REDIRECT_URI`. None are secrets — a public SPA client id and hosted-UI domain are safe in the browser bundle; the security boundary is the API's JWT authorizer.

**Lambda env vars** (wired by the template): `EXPENSES_TABLE`, `UPLOADS_BUCKET`, `SHEETS_BUCKET`, the queue URLs, `BEDROCK_MODEL_ID`, `LOG_HMAC_SECRET`, and `SES_FROM_ADDRESS`.

---

## API reference

All routes sit behind a Cognito JWT authorizer; the caller's `user_id` is taken only from the validated `sub` claim.

| Method | Path | Description |
|---|---|---|
| POST | `/uploads/presign` | Presigned upload for `uploads/{sub}/…` |
| GET | `/bills?period=&status=` | List bills for a reporting period |
| GET | `/bills/{id}` | One bill (404 empty if not owned) |
| PATCH | `/bills/{id}` | Apply a correction |
| DELETE | `/bills/{id}` | Soft-delete a bill |
| DELETE | `/bills/{id}/object` | Hard-delete the stored image, keep the record |
| POST | `/bills/{id}/resolve-duplicate` | `{"distinct": true\|false}` |
| POST | `/bills/{id}/reprocess` | Re-run a failed bill |
| GET | `/bills/{id}/audit` | Audit-log entries |
| GET | `/totals?period=` | Month totals, category subtotals, deltas, grand totals, anomalies, needs-review count |
| GET | `/anomalies?period=` | Anomaly flags for a period |
| GET | `/sheet?period=` | `all` → presigned CSV link; a narrower period → CSV rendered on the fly |
| GET / PUT | `/settings` | User settings (time zone, currencies, email, threshold) |

`period` accepts a single `YYYY-MM`, an inclusive `YYYY-MM..YYYY-MM` range, or `all`; it defaults to the current month.

---

## Security & privacy

- **Auth:** Cognito JWT on every route; identity from the `sub` claim only, so cross-user access is structurally impossible.
- **Storage:** S3 buckets have Block Public Access enabled, SSE-S3 encryption, and TLS-only bucket policies. DynamoDB uses per-user leading-key scoping.
- **IAM:** per-handler least-privilege roles with no wildcard resources (except Textract, which has no resource-level permissions); the Bedrock policy names exactly one model ARN.
- **Logs:** a privacy-safe logger accepts only a fixed field allow-list and an HMAC pseudonym of `user_id` — amounts, biller names, and raw identifiers are never logged.

---

## Cost controls

- Cheap guards (size, media type, quota) run before any paid Textract/Bedrock call.
- Exactly one Textract call and one Bedrock call per bill per attempt; one summary call per month per run, skipped when the month's data is unchanged.
- A monthly AWS Budget (default 20 USD) with 80% / 100% notifications, plus CloudWatch alarms for DLQ depth and stuck-processing records.
- S3 lifecycle rules transition uploads to Standard-IA and expire temp objects; log retention is 14 days.

---

Built with a spec-driven workflow (requirements → design → tasks) and validated with property-based testing over the pure `core` package.
