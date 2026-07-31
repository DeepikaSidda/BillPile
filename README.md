# Weekend Annoying Task Challenge: BillPile

## Introduction

We all have that one chore we keep putting off. For me it was sorting the monthly bills — a growing pile of receipts and PDFs that had to be typed into a spreadsheet by hand. So this weekend I decided to make the chore disappear. BillPile is a small app that reads your bills for you and turns them into one clean, trustworthy spreadsheet. Here's what it does, how I built it, and what I picked up along the way.

## Vision & What the App Does

Every month someone in the house has to type all the bills into a spreadsheet — electricity, water, internet, rent, plus a pile of shop receipts. It's boring and easy to get wrong.

**BillPile** does it for you. You upload a photo or PDF of each bill, and the app reads it, sorts it into the right month, tags it with a category, and builds one spreadsheet with monthly totals and a grand total. It also writes a short summary of the month, points out when a regular bill is missing or unusually high, skips duplicates, and emails you a wrap-up when the month ends.

The main rule: **all the numbers are calculated by code, never by the AI.** The AI only picks a category and writes the summary text.

## How I Built It

I built it spec-first in Kiro. I wrote down clear requirements, then a design, then the code — so I always knew what "done" looked like before starting.

A few decisions made it simple:

- **Keep the math pure.** All the totals and sorting logic live in plain code with no AWS in it, so it's fast and easy to test.
- **Recompute instead of patching.** Every change rebuilds the whole spreadsheet from scratch. That avoids a whole class of "the total is wrong" bugs.
- **One step at a time.** Each part of the pipeline is a small function triggered by the previous one.

The trickiest parts were handling money safely (I store amounts as whole numbers, never decimals) and stopping the AI from inventing figures (if it does, I throw its text away and use the real numbers).

## AWS Services Used / Architecture Overview

- **S3** — stores uploaded bills and the final spreadsheet
- **SQS + Lambda** — runs each step: ingest, extract, categorize, publish
- **Textract** — reads the text and amounts off each bill
- **Bedrock (Nova Lite)** — the AI: picks the category and writes the summary
- **DynamoDB** — stores all the records
- **API Gateway + Cognito** — the login and API for the web page
- **EventBridge + SES** — sends the monthly email
- **CloudFront + S3** — serves the web page

**How the agent is triggered:** uploading a bill to S3 kicks off everything automatically — no button to press.

```mermaid
flowchart LR
    U[Upload bill] --> S3[(S3)]
    S3 --> L1[Ingest] --> L2[Extract] --> TX[Textract]
    L2 --> L3[Categorize] --> BR[Bedrock]
    L3 --> L4[Build sheet] --> OUT[(expenses.csv)]
    EB[Scheduler] --> MAIL[Email via SES]
```

## What I Learned

- Writing a clear spec first saved me time later — most questions were already answered.
- Keeping the math separate from AWS made testing quick and painless.
- The AI is great for writing and labeling, but the numbers should always come from code.
- Small serverless pieces (S3, SQS, Lambda) fit together into something reliable without much heavy lifting.

BillPile started as a boring weekend chore and turned into a spreadsheet I can actually trust.
