# Requirements Document

## Introduction

This feature is a monthly expense tracker built on AWS. A household member uploads every bill and receipt for the month — electricity, water, gas, internet, mobile, rent, subscriptions, insurance, credit card statements, and ordinary shop receipts — into an S3 bucket. Each upload is analyzed automatically: text and fields are extracted with Amazon Textract, an expense category is assigned with Amazon Bedrock, and the bill is assigned to exactly one expense month.

The output is a single consolidated spreadsheet that holds every bill together with monthly grouping and totals: one detail row per bill, a per-category subtotal for each month, a total for each month, and a grand total across all months reported per currency. The sheet regenerates after every change — a new bill, a correction, or a deletion — so totals are never stale.

On top of the totals, the system compares the current month against the previous month per category, detects recurring billers and flags missing or unusually large bills, excludes suspected duplicates from totals so a monthly total is never silently inflated, and emails a monthly close-out shortly after each month ends. All numeric aggregation is computed in code; Amazon Bedrock is used only to write plain-language prose over numbers the system has already computed.

The must-have path is weekend-scoped: upload bills to S3 → automatic analysis → one sheet with per-month totals and a grand total. Items marked **[Optional]** are explicitly out of the must-have path.

## Glossary

- **System**: The complete monthly expense tracker, comprising all components named in this glossary.
- **Bill**: Any uploaded document representing money spent or owed, including household bills, invoices, statements, and retail receipts.
- **Bill_Record**: The stored structured representation of one Bill, containing extracted fields, assigned category, assigned Expense_Month, status, and audit fields.
- **Expense_Month**: A calendar month identified by a `YYYY-MM` string, evaluated in the User_Time_Zone.
- **User_Time_Zone**: The IANA time zone string stored in the User_Settings record for a User.
- **User**: An authenticated principal who owns uploaded Bills and the resulting Sheet_Set.
- **User_Settings**: The stored per-User configuration record containing User_Time_Zone, Reporting_Currency list, Notification_Email, and Increase_Threshold.
- **Ingestion_Service**: The component triggered by S3 object creation events that registers an upload and starts processing.
- **Extraction_Service**: The component that invokes Amazon Textract and maps Textract output to Extracted_Fields.
- **Extracted_Fields**: The set of field values read from a Bill: document_type, biller_name, bill_number, billing_period_start, billing_period_end, due_date, purchase_date, amount_due, total_amount, currency, paid_flag, and line items.
- **Categorization_Service**: The component that invokes Amazon Bedrock to assign one Category to a Bill_Record.
- **Category**: One member of the Category_Domain.
- **Category_Domain**: The fixed set `{Rent, Electricity, Water, Gas, Internet, Mobile, Insurance, Subscriptions, Groceries, Dining, Travel, Fuel, Healthcare, Education, Other}`.
- **Month_Assigner**: The component that computes the Expense_Month of a Bill_Record.
- **Aggregation_Engine**: The component that computes Category_Subtotal, Month_Total, Grand_Total, Category_Delta, and Recurring_Biller state from Bill_Records.
- **Aggregate_Set**: The complete set of numeric values produced by the Aggregation_Engine for a User.
- **Category_Subtotal**: The sum of Amount_Minor for all Included Bill_Records in one Expense_Month, one Category, and one currency.
- **Month_Total**: The sum of Amount_Minor for all Included Bill_Records in one Expense_Month and one currency.
- **Grand_Total**: The sum of Amount_Minor for all Included Bill_Records of a User in one currency across all Expense_Months.
- **Category_Delta**: The signed difference between a Category_Subtotal for an Expense_Month and the Category_Subtotal for the immediately preceding Expense_Month, in one currency.
- **Amount_Minor**: A Bill amount stored as a signed integer count of the currency's minor units.
- **Included**: The state of a Bill_Record that is counted in totals, being a Bill_Record whose Status is `confirmed` or `needs_review` and that is not Deleted and not Suspected_Duplicate.
- **Excluded**: The state of a Bill_Record that is not counted in totals, being a Bill_Record that is Deleted or Suspected_Duplicate.
- **Status**: One of `processing`, `confirmed`, `needs_review`, `suspected_duplicate`, `failed`, `deleted`.
- **Needs_Review**: The Status value `needs_review`, assigned when any Confidence_Score falls below the Confidence_Threshold.
- **Confidence_Score**: A value in the range 0.0 to 1.0 reported for an extracted field or for an assigned Category.
- **Confidence_Threshold**: The value 0.80.
- **Content_Hash**: The SHA-256 digest of the uploaded object bytes.
- **Suspected_Duplicate**: The state of a Bill_Record that matches a Duplicate_Key of an existing Included Bill_Record of the same User.
- **Duplicate_Key**: The tuple (normalized biller_name, billing_period_start, billing_period_end, currency, Amount_Minor) of a Bill_Record.
- **Recurring_Biller**: A normalized biller_name that has at least one Included Bill_Record in at least 2 of the 3 Expense_Months immediately preceding the current Expense_Month.
- **Recurrence_Window**: The 3 Expense_Months immediately preceding the current Expense_Month.
- **Anomaly_Flag**: One of `missing_expected_bill`, `unusual_increase`, `suspected_duplicate`.
- **Increase_Threshold**: The percentage value above which a Category_Delta or a biller increase is flagged, defaulting to 25 percent.
- **Sheet_Set**: The generated spreadsheet output for a User, consisting of the Consolidated_Sheet and the Summary_Documents.
- **Consolidated_Sheet**: A single CSV file named `expenses.csv` containing all Bill_Records of a User with monthly grouping, subtotals, and totals, in the layout defined in Requirement 8.
- **Summary_Document**: A plain-text file named `summary-<YYYY-MM>.txt` containing the prose summary of one Expense_Month.
- **Sheet_Generator**: The component that writes the Sheet_Set.
- **Summary_Writer**: The component that invokes Amazon Bedrock to produce a Summary_Document from the Aggregate_Set.
- **API_Service**: The HTTP API through which a User lists, corrects, deletes, and downloads Bills and the Sheet_Set.
- **Web_App**: The browser front end that calls the API_Service.
- **Notification_Service**: The component that sends the Monthly_Close_Out message.
- **Monthly_Close_Out**: The email message summarizing one completed Expense_Month.
- **Reporting_Period**: A selection of Expense_Months, expressed as a single month, an inclusive range of months, or all months.
- **Correction**: A User-supplied value that replaces a machine-derived field value on a Bill_Record.
- **Retry_Limit**: The value 3, being the maximum number of processing attempts for one upload.
- **DLQ**: The dead-letter queue that receives upload events that exhaust the Retry_Limit.
- **Audit_Log**: The append-only record of every state change to a Bill_Record.

## Requirements

### Requirement 1: Bill Upload and Automatic Ingestion

**User Story:** As a household member, I want to drop every bill and receipt into one place, so that analysis starts without any further action from me.

#### Acceptance Criteria

1. WHEN an object is created under the prefix `uploads/{user_id}/` in the S3 bucket, THE Ingestion_Service SHALL create a Bill_Record with Status `processing` and record the object key, the upload timestamp, and the owning User.
2. WHEN the Ingestion_Service creates a Bill_Record, THE Ingestion_Service SHALL compute the Content_Hash of the uploaded object bytes and store the Content_Hash on the Bill_Record.
3. THE Ingestion_Service SHALL accept objects with the media types `image/jpeg`, `image/png`, `image/heic`, and `application/pdf`.
4. IF an object has a media type outside the accepted set, THEN THE Ingestion_Service SHALL set the Bill_Record Status to `failed`, record the reason `unsupported_media_type`, and stop processing that object.
5. IF an object exceeds 10 megabytes, THEN THE Ingestion_Service SHALL set the Bill_Record Status to `failed` and record the reason `object_too_large`.
6. WHEN a Bill_Record reaches Status `processing`, THE Ingestion_Service SHALL invoke the Extraction_Service exactly once for that Bill_Record.
7. WHERE the Web_App upload control is used, THE API_Service SHALL issue a pre-signed S3 URL scoped to the prefix `uploads/{user_id}/` of the requesting User.

### Requirement 2: Idempotent Processing

**User Story:** As a household member, I want re-uploading the same file to be harmless, so that a retried or duplicated upload never inflates my totals.

#### Acceptance Criteria

1. WHEN the Ingestion_Service computes a Content_Hash that equals the Content_Hash of an existing non-deleted Bill_Record of the same User, THE Ingestion_Service SHALL link the new object key to the existing Bill_Record and stop further processing of the new object.
2. WHEN the Ingestion_Service links a new object key to an existing Bill_Record, THE Aggregation_Engine SHALL leave every Category_Subtotal, Month_Total, and Grand_Total unchanged.
3. WHEN the same S3 upload event is delivered more than once, THE Ingestion_Service SHALL produce the same Bill_Record set as a single delivery of that event.
4. WHEN the Extraction_Service is invoked more than once for the same Bill_Record with the same object bytes, THE Extraction_Service SHALL store Extracted_Fields equal to the values stored by the first invocation.

### Requirement 3: Bill and Receipt Field Extraction

**User Story:** As a household member, I want the provider, period, and amount read off each bill, so that I do not type them in myself.

#### Acceptance Criteria

1. WHEN the Extraction_Service processes a Bill_Record, THE Extraction_Service SHALL invoke Amazon Textract expense analysis and store the returned values as Extracted_Fields together with a Confidence_Score for each stored field.
2. WHEN the Extraction_Service processes a Bill_Record, THE Extraction_Service SHALL classify document_type as one of `bill`, `statement`, or `receipt`.
3. WHERE the document_type is `bill` or `statement`, THE Extraction_Service SHALL attempt to populate biller_name, bill_number, billing_period_start, billing_period_end, due_date, amount_due, currency, and paid_flag.
4. WHERE the document_type is `receipt`, THE Extraction_Service SHALL attempt to populate biller_name, purchase_date, total_amount, and currency.
5. WHEN the Extraction_Service stores a monetary value, THE Extraction_Service SHALL store the value as Amount_Minor together with an ISO 4217 currency code.
6. IF the currency code is absent from the document, THEN THE Extraction_Service SHALL store the first Reporting_Currency from User_Settings and set the currency Confidence_Score to 0.0.
7. IF Amazon Textract returns no monetary total for a Bill_Record, THEN THE Extraction_Service SHALL set the Bill_Record Status to Needs_Review and record the reason `amount_not_found`.
8. WHEN the Extraction_Service completes for a Bill_Record, THE Extraction_Service SHALL invoke the Categorization_Service for that Bill_Record.

### Requirement 4: Expense Category Assignment

**User Story:** As a household member, I want each bill labelled with the kind of expense it is, so that the sheet shows where the money goes.

#### Acceptance Criteria

1. WHEN the Categorization_Service processes a Bill_Record, THE Categorization_Service SHALL invoke Amazon Bedrock and assign exactly one Category from the Category_Domain to that Bill_Record.
2. IF the value returned by Amazon Bedrock is outside the Category_Domain, THEN THE Categorization_Service SHALL assign the Category `Other` and set the Category Confidence_Score to 0.0.
3. WHEN the Categorization_Service assigns a Category, THE Categorization_Service SHALL store the Category Confidence_Score reported for that assignment.
4. WHEN a Bill_Record carries a User Correction to the Category field, THE Categorization_Service SHALL retain the corrected Category and skip reassignment.
5. WHEN the Categorization_Service completes for a Bill_Record, THE Month_Assigner SHALL assign the Expense_Month for that Bill_Record.

### Requirement 5: Expense Month Assignment

**User Story:** As a household member, I want every bill to land in one month, so that each monthly total is complete and unambiguous.

#### Acceptance Criteria

1. THE Month_Assigner SHALL assign exactly one Expense_Month to every Bill_Record whose Status differs from `failed`.
2. WHERE the document_type is `bill` or `statement` AND billing_period_end holds a value, THE Month_Assigner SHALL derive the Expense_Month from billing_period_end.
3. WHERE the document_type is `bill` or `statement` AND billing_period_end holds no value AND purchase_date holds a value, THE Month_Assigner SHALL derive the Expense_Month from purchase_date.
4. WHERE the document_type is `receipt` AND purchase_date holds a value, THE Month_Assigner SHALL derive the Expense_Month from purchase_date.
5. IF no billing_period_end value and no purchase_date value are available for a Bill_Record, THEN THE Month_Assigner SHALL derive the Expense_Month from the upload timestamp and record the reason `month_from_upload_date`.
6. WHEN the Month_Assigner derives an Expense_Month from a date, THE Month_Assigner SHALL convert that date to the User_Time_Zone before formatting the `YYYY-MM` value.
7. WHEN the Month_Assigner assigns an Expense_Month, THE Month_Assigner SHALL record which of the four source rules produced that assignment on the Bill_Record.
8. WHEN the Month_Assigner completes for a Bill_Record, THE System SHALL evaluate the Duplicate_Key of that Bill_Record as defined in Requirement 6.

### Requirement 6: Duplicate Detection Within a Month

**User Story:** As a household member, I want the same bill uploaded twice to be counted once, so that a monthly total is never silently inflated.

#### Acceptance Criteria

1. WHEN a Bill_Record has a Duplicate_Key equal to the Duplicate_Key of an existing Included Bill_Record of the same User, THE System SHALL set the Status of the later-uploaded Bill_Record to `suspected_duplicate` and attach the Anomaly_Flag `suspected_duplicate`.
2. WHILE a Bill_Record holds Status `suspected_duplicate`, THE Aggregation_Engine SHALL exclude that Bill_Record from every Category_Subtotal, Month_Total, Grand_Total, and Category_Delta.
3. WHEN the System compares biller_name values for a Duplicate_Key, THE System SHALL compare the values after trimming whitespace, collapsing internal whitespace to single spaces, and converting to lower case.
4. WHEN a User confirms that a Bill_Record with Status `suspected_duplicate` is a distinct Bill, THE API_Service SHALL set that Bill_Record Status to `confirmed` and THE Aggregation_Engine SHALL include that Bill_Record in totals.
5. WHEN a User confirms that a Bill_Record with Status `suspected_duplicate` is a repeat of an existing Bill, THE API_Service SHALL set that Bill_Record Status to `deleted`.
6. THE Consolidated_Sheet SHALL list every Bill_Record with Status `suspected_duplicate` in the `SUSPECTED_DUPLICATE` section defined in Requirement 8.

### Requirement 7: Consolidated Monthly Sheet

**User Story:** As a household member, I want one sheet holding every bill with monthly totals, so that I can see the month's spending in a single place.

#### Acceptance Criteria

1. THE Sheet_Generator SHALL write exactly one Consolidated_Sheet per User containing every non-deleted Bill_Record of that User.
2. THE Consolidated_Sheet SHALL contain one `DETAIL` row for each Included Bill_Record, carrying the Expense_Month, the effective date, the biller_name, the Category, the currency, and the amount.
3. THE Consolidated_Sheet SHALL contain one `MONTH_TOTAL` row for each pair of Expense_Month and currency for which at least one Included Bill_Record exists.
4. THE Consolidated_Sheet SHALL contain one `CATEGORY_TOTAL` row for each triple of Expense_Month, Category, and currency for which at least one Included Bill_Record exists.
5. THE Consolidated_Sheet SHALL contain one `GRAND_TOTAL` row for each currency for which at least one Included Bill_Record exists.
6. WHEN a Bill_Record is created, corrected, deleted, or changes Status, THE Sheet_Generator SHALL regenerate the Consolidated_Sheet of the owning User within 60 seconds of that change.
7. WHEN the Sheet_Generator writes the Consolidated_Sheet, THE Sheet_Generator SHALL write the complete file to a temporary object key and then replace the published object key in a single operation.
8. WHERE two Sheet_Generator runs are triggered for the same User, THE Sheet_Generator SHALL publish the Consolidated_Sheet computed from the later Bill_Record state.
9. **[Optional]** THE Sheet_Generator SHALL write an XLSX workbook containing one summary tab and one detail tab per Expense_Month.

### Requirement 8: Sheet Layout and Deterministic Ordering

**User Story:** As a household member, I want the sheet laid out the same way every time, so that I can read it and diff it reliably.

#### Acceptance Criteria

1. THE Consolidated_Sheet SHALL be a single CSV file whose first row is the header `record_type,expense_month,date,biller,category,currency,amount,status,note`.
2. THE Consolidated_Sheet SHALL order Expense_Month sections by ascending Expense_Month value.
3. WHERE an Expense_Month section is emitted, THE Consolidated_Sheet SHALL place `DETAIL` rows first, then `CATEGORY_TOTAL` rows, then `CATEGORY_DELTA` rows, then `MONTH_TOTAL` rows.
4. THE Consolidated_Sheet SHALL order `DETAIL` rows within an Expense_Month section by ascending Category, then ascending date, then ascending Bill_Record identifier.
5. THE Consolidated_Sheet SHALL order `CATEGORY_TOTAL` rows and `CATEGORY_DELTA` rows within an Expense_Month section by ascending Category, then ascending currency.
6. THE Consolidated_Sheet SHALL emit `GRAND_TOTAL` rows after the last Expense_Month section, ordered by ascending currency.
7. THE Consolidated_Sheet SHALL emit a `NEEDS_REVIEW` section and then a `SUSPECTED_DUPLICATE` section after the `GRAND_TOTAL` rows, each ordered by ascending Expense_Month, then ascending Bill_Record identifier.
8. WHEN the Sheet_Generator writes an amount, THE Sheet_Generator SHALL convert Amount_Minor to a fixed-point decimal string using the minor-unit exponent of the row currency.
9. WHEN the Sheet_Generator writes a field value containing a comma, a double quote, or a line break, THE Sheet_Generator SHALL quote that field and escape embedded double quotes by doubling, as defined by RFC 4180.
10. WHEN the Sheet_Generator runs twice over an unchanged set of Bill_Records, THE Sheet_Generator SHALL produce byte-identical Consolidated_Sheet content.

### Requirement 9: Totals Arithmetic

**User Story:** As a household member, I want the totals to add up exactly, so that I can trust the numbers.

#### Acceptance Criteria

1. THE Aggregation_Engine SHALL compute every Category_Subtotal, Month_Total, Grand_Total, and Category_Delta using integer Amount_Minor arithmetic.
2. THE Aggregation_Engine SHALL compute each Month_Total as the sum of the Category_Subtotal values for that Expense_Month and currency.
3. THE Aggregation_Engine SHALL compute each Grand_Total as the sum of the Month_Total values for that currency across all Expense_Months.
4. THE Aggregation_Engine SHALL compute each total separately per currency and SHALL hold amounts of different currencies in separate totals.
5. THE Aggregation_Engine SHALL count each Included Bill_Record in exactly one Category_Subtotal and exactly one Month_Total per currency.
6. WHEN the Aggregation_Engine computes totals, THE Aggregation_Engine SHALL include Bill_Records with Status `needs_review` and SHALL exclude Bill_Records with Status `deleted`, `suspected_duplicate`, or `failed`.

### Requirement 10: Month-Over-Month Comparison

**User Story:** As a household member, I want to see how this month compares with last month, so that I notice rising costs.

#### Acceptance Criteria

1. THE Aggregation_Engine SHALL compute a Category_Delta for each triple of Expense_Month, Category, and currency for which a Category_Subtotal exists in that Expense_Month or in the immediately preceding Expense_Month.
2. THE Aggregation_Engine SHALL compute each Category_Delta as the Category_Subtotal of the Expense_Month minus the Category_Subtotal of the immediately preceding Expense_Month, treating an absent Category_Subtotal as 0.
3. WHERE the preceding Category_Subtotal is greater than 0, THE Aggregation_Engine SHALL compute the percentage change as the Category_Delta divided by the preceding Category_Subtotal, rounded to one decimal place.
4. IF the preceding Category_Subtotal equals 0 AND the current Category_Subtotal is greater than 0, THEN THE Aggregation_Engine SHALL record the percentage change as `new` rather than a numeric value.
5. WHEN a percentage change exceeds the Increase_Threshold, THE Aggregation_Engine SHALL attach the Anomaly_Flag `unusual_increase` to that Expense_Month and Category pair.
6. THE Consolidated_Sheet SHALL emit one `CATEGORY_DELTA` row per Category_Delta, carrying the absolute change in the amount column and the percentage change in the note column.

### Requirement 11: Recurring Bill Awareness

**User Story:** As a household member, I want to be told when a regular bill is missing or unusually large, so that I do not miss a payment or overpay.

#### Acceptance Criteria

1. THE Aggregation_Engine SHALL classify a normalized biller_name as a Recurring_Biller when Included Bill_Records exist for that biller_name in at least 2 of the 3 Expense_Months of the Recurrence_Window.
2. WHEN a Recurring_Biller has no Included Bill_Record in the current Expense_Month AND the current day of month in the User_Time_Zone is later than the latest day of month observed for that Recurring_Biller within the Recurrence_Window, THE Aggregation_Engine SHALL attach the Anomaly_Flag `missing_expected_bill` for that Recurring_Biller and Expense_Month.
3. WHEN an Included Bill_Record of a Recurring_Biller exceeds the mean Amount_Minor of that Recurring_Biller across the Recurrence_Window by more than the Increase_Threshold, THE Aggregation_Engine SHALL attach the Anomaly_Flag `unusual_increase` to that Bill_Record.
4. THE Aggregation_Engine SHALL derive Recurring_Biller classification and every Anomaly_Flag from the stored Bill_Record set only, independent of the order in which Bill_Records were uploaded.
5. THE API_Service SHALL return every Anomaly_Flag for a Reporting_Period when a User requests the anomalies of that Reporting_Period.

### Requirement 12: Plain-Language Monthly Summary

**User Story:** As a household member, I want a short written summary of the month, so that I understand the numbers without reading every row.

#### Acceptance Criteria

1. WHEN the Aggregation_Engine completes a run for an Expense_Month, THE Summary_Writer SHALL invoke Amazon Bedrock with the Aggregate_Set of that Expense_Month and write a Summary_Document.
2. THE Summary_Writer SHALL supply Amazon Bedrock with the Month_Total, every Category_Subtotal, every Category_Delta, the largest single Included Bill_Record, and every Anomaly_Flag of that Expense_Month.
3. THE Summary_Writer SHALL instruct Amazon Bedrock to produce prose of at most 120 words that reports the largest Category, the largest single Bill, and every Category carrying the Anomaly_Flag `unusual_increase`.
4. THE Summary_Writer SHALL take every numeric value that appears in the Summary_Document from the Aggregate_Set computed by the Aggregation_Engine.
5. IF the text returned by Amazon Bedrock contains a monetary figure that is absent from the Aggregate_Set of that Expense_Month, THEN THE Summary_Writer SHALL discard the returned text and write a Summary_Document rendered from a fixed template over the Aggregate_Set.
6. IF Amazon Bedrock returns an error for a Summary_Document request, THEN THE Summary_Writer SHALL write a Summary_Document rendered from a fixed template over the Aggregate_Set and record the reason `summary_model_unavailable`.

### Requirement 13: Low Confidence and Review Queue

**User Story:** As a household member, I want uncertain readings surfaced, so that I can fix them before trusting the total.

#### Acceptance Criteria

1. WHEN any stored Confidence_Score of a Bill_Record falls below the Confidence_Threshold, THE System SHALL set that Bill_Record Status to Needs_Review and record each field whose Confidence_Score fell below the Confidence_Threshold.
2. WHILE a Bill_Record holds Status `needs_review`, THE Aggregation_Engine SHALL include that Bill_Record in totals and THE Consolidated_Sheet SHALL set the status column of the corresponding `DETAIL` row to `needs_review`.
3. THE API_Service SHALL return the count of Bill_Records with Status `needs_review` for a requested Reporting_Period.
4. WHEN a User submits a Correction for every field recorded as low confidence on a Bill_Record, THE API_Service SHALL set that Bill_Record Status to `confirmed`.

### Requirement 14: Corrections

**User Story:** As a household member, I want to fix a wrong reading, so that the sheet reflects reality.

#### Acceptance Criteria

1. THE API_Service SHALL accept a Correction to the biller_name, Category, currency, amount, billing_period_start, billing_period_end, purchase_date, due_date, and Expense_Month fields of a Bill_Record.
2. WHEN a Correction is stored for a field, THE System SHALL report the corrected value for that field in every subsequent read, aggregation, and Sheet_Set generation.
3. WHEN the Extraction_Service or the Categorization_Service reprocesses a Bill_Record that carries a Correction for a field, THE System SHALL retain the corrected value for that field.
4. WHEN a Correction changes a date that the Month_Assigner used as the Expense_Month source, THE Month_Assigner SHALL recompute the Expense_Month of that Bill_Record using the rules of Requirement 5.
5. WHEN a Correction sets the Expense_Month field directly, THE Month_Assigner SHALL retain the corrected Expense_Month and skip recomputation.
6. WHEN a Correction moves a Bill_Record to a different Expense_Month, THE Aggregation_Engine SHALL reduce the Month_Total of the previous Expense_Month by the Bill_Record amount and increase the Month_Total of the new Expense_Month by the Bill_Record amount.
7. WHEN a Correction is stored, THE System SHALL append the field name, the previous value, the new value, the acting User, and the timestamp to the Audit_Log.
8. WHEN a Correction is stored, THE Sheet_Generator SHALL regenerate the Sheet_Set of the owning User.

### Requirement 15: Deletion

**User Story:** As a household member, I want to remove a bill that does not belong, so that my totals stay accurate.

#### Acceptance Criteria

1. WHEN a User deletes a Bill_Record, THE API_Service SHALL set the Status of that Bill_Record to `deleted` and record the deletion timestamp.
2. WHEN a Bill_Record reaches Status `deleted`, THE Aggregation_Engine SHALL reduce the Month_Total of the Expense_Month of that Bill_Record and the Grand_Total of the currency of that Bill_Record by the amount of that Bill_Record.
3. WHEN a Bill_Record reaches Status `deleted`, THE Sheet_Generator SHALL exclude that Bill_Record from every section of the Consolidated_Sheet.
4. WHEN a User deletes a Bill_Record, THE System SHALL append the deletion to the Audit_Log.
5. WHEN a User deletes a Bill_Record a second time, THE API_Service SHALL leave the Bill_Record Status at `deleted` and SHALL leave every total unchanged.
6. WHERE a User requests removal of the stored image, THE API_Service SHALL delete the S3 object and retain the Bill_Record with Status `deleted`.

### Requirement 16: Reporting Period Selection

**User Story:** As a household member, I want to view or download a chosen month or range, so that I can look at the period I care about.

#### Acceptance Criteria

1. THE API_Service SHALL accept a Reporting_Period expressed as a single `YYYY-MM` month, as an inclusive `YYYY-MM` start and end pair, or as the value `all`.
2. WHEN a User requests the Consolidated_Sheet for a Reporting_Period, THE API_Service SHALL return a Consolidated_Sheet restricted to the Expense_Months of that Reporting_Period, including the `MONTH_TOTAL`, `CATEGORY_TOTAL`, `CATEGORY_DELTA`, and `GRAND_TOTAL` rows computed over that restriction.
3. IF a Reporting_Period start value is later than the end value, THEN THE API_Service SHALL return HTTP status 400 and the error code `invalid_reporting_period`.
4. IF a Reporting_Period holds no Bill_Record, THEN THE API_Service SHALL return a Consolidated_Sheet containing the header row and a `GRAND_TOTAL` row with amount 0 for the first Reporting_Currency.
5. WHEN a User requests the totals of a Reporting_Period, THE API_Service SHALL return the Month_Total, the Category_Subtotal set, the Category_Delta set, the Grand_Total, and the Anomaly_Flag set for that Reporting_Period.
6. THE API_Service SHALL default the Reporting_Period to the current Expense_Month when a request omits the Reporting_Period.

### Requirement 17: Web Front End

**User Story:** As a household member, I want a simple page to upload bills and see this month's spending, so that I can use the tracker from a browser.

#### Acceptance Criteria

1. THE Web_App SHALL present an upload control that sends selected files to the pre-signed S3 URL issued by the API_Service.
2. THE Web_App SHALL display the Month_Total and the Category_Subtotal breakdown of the selected Reporting_Period above the Bill list.
3. THE Web_App SHALL present a Reporting_Period selector offering a single month, a month range, and all months.
4. THE Web_App SHALL display the Category_Delta and percentage change of the selected Expense_Month against the immediately preceding Expense_Month per Category.
5. THE Web_App SHALL display the count of Bill_Records with Status `needs_review` and SHALL provide a control that filters the Bill list to those Bill_Records.
6. THE Web_App SHALL provide controls that submit a Correction, delete a Bill_Record, and resolve a Bill_Record with Status `suspected_duplicate`.
7. THE Web_App SHALL provide a download control that retrieves the Consolidated_Sheet for the selected Reporting_Period.
8. WHILE a Bill_Record holds Status `processing`, THE Web_App SHALL display the Status value for that Bill_Record.
9. THE Web_App SHALL display every Anomaly_Flag of the selected Reporting_Period.

### Requirement 18: Monthly Close-Out Notification

**User Story:** As a household member, I want a monthly email when the month closes, so that I get the summary without opening the app.

#### Acceptance Criteria

1. WHEN 09:00 in the User_Time_Zone is reached on the second day of an Expense_Month, THE Notification_Service SHALL send a Monthly_Close_Out for the immediately preceding Expense_Month to the Notification_Email.
2. THE Monthly_Close_Out SHALL report the Month_Total per currency, the Category_Subtotal breakdown, the Category_Delta against the preceding Expense_Month, the count of Bill_Records with Status `needs_review`, every Anomaly_Flag, and a link to the Consolidated_Sheet.
3. THE Monthly_Close_Out SHALL include the Summary_Document text of the reported Expense_Month.
4. WHEN a Bill_Record is added, corrected, or deleted for an Expense_Month for which a Monthly_Close_Out was already sent, THE Aggregation_Engine SHALL recompute the totals of that Expense_Month and THE Sheet_Generator SHALL regenerate the Sheet_Set.
5. WHEN a Bill_Record is added to an Expense_Month for which a Monthly_Close_Out was already sent, THE System SHALL mark that Bill_Record `late_arrival` and THE Notification_Service SHALL report the revised total of that Expense_Month in the next Monthly_Close_Out under a `revised prior month` section.
6. IF an Expense_Month holds no Included Bill_Record, THEN THE Notification_Service SHALL skip the Monthly_Close_Out for that Expense_Month.
7. **[Optional]** WHEN 09:00 in the User_Time_Zone is reached on the fifteenth day of an Expense_Month, THE Notification_Service SHALL send a mid-month progress note reporting the Month_Total to date and the Category_Subtotal breakdown to date.

### Requirement 19: Failure Handling

**User Story:** As a household member, I want a failed upload to be retried and recorded, so that no bill disappears silently.

#### Acceptance Criteria

1. IF the Extraction_Service, the Categorization_Service, the Aggregation_Engine, or the Sheet_Generator returns an error for a Bill_Record, THEN THE System SHALL retry that step until the number of attempts reaches the Retry_Limit, using exponential backoff starting at 2 seconds.
2. WHEN the number of attempts for an upload event reaches the Retry_Limit, THE System SHALL send that upload event to the DLQ, set the Bill_Record Status to `failed`, and record the error reason on the Bill_Record.
3. WHILE a Bill_Record holds Status `failed`, THE Aggregation_Engine SHALL exclude that Bill_Record from every total and THE API_Service SHALL report that Bill_Record with the recorded error reason.
4. WHEN a User requests reprocessing of a Bill_Record with Status `failed`, THE System SHALL set the Status to `processing` and invoke the Extraction_Service for that Bill_Record.
5. WHEN a Sheet_Generator run fails, THE System SHALL retain the previously published Consolidated_Sheet.
6. WHEN a step is retried after a partial write, THE System SHALL produce the same Bill_Record state as a single successful attempt.

### Requirement 20: Security and Per-User Isolation

**User Story:** As a household member, I want only my own bills visible to me, so that my financial data stays private.

#### Acceptance Criteria

1. THE API_Service SHALL require an authenticated User identity on every request.
2. WHEN a User requests a Bill_Record, a Sheet_Set, a total, or a Summary_Document owned by a different User, THE API_Service SHALL return HTTP status 404 and SHALL exclude the requested content from the response.
3. THE Aggregation_Engine SHALL compute every total from Bill_Records owned by a single User.
4. THE System SHALL encrypt uploaded objects, Bill_Records, and Sheet_Sets at rest and SHALL transmit every request over TLS.
5. THE System SHALL grant each component the least privilege required, restricting the Extraction_Service and the Sheet_Generator to the S3 prefixes of the User being processed.
6. WHEN the API_Service issues a pre-signed S3 URL, THE API_Service SHALL limit the URL to write access, to the prefix `uploads/{user_id}/` of the requesting User, and to a lifetime of 15 minutes.
7. THE System SHALL exclude Bill amounts, biller names, and User identifiers from log messages.

### Requirement 21: Cost Guardrails

**User Story:** As a household member, I want the running cost bounded, so that a mistake does not produce a large bill.

#### Acceptance Criteria

1. THE System SHALL limit each User to 300 processed uploads per Expense_Month.
2. IF a User exceeds the monthly upload limit, THEN THE Ingestion_Service SHALL set the Bill_Record Status to `failed` with the reason `quota_exceeded` and SHALL skip the Extraction_Service invocation.
3. THE Categorization_Service SHALL invoke Amazon Bedrock at most once per Bill_Record per processing attempt.
4. THE Summary_Writer SHALL invoke Amazon Bedrock at most once per Expense_Month per Aggregation_Engine run and SHALL skip the invocation when the Aggregate_Set of that Expense_Month is unchanged since the previous run.
5. THE System SHALL raise an alarm when the accumulated monthly AWS spend for the deployment exceeds 20 United States dollars.
6. THE System SHALL transition uploaded objects older than 90 days to infrequent-access storage.

### Requirement 22: Observability

**User Story:** As the operator, I want to see what the pipeline did, so that I can diagnose a stuck or wrong bill.

#### Acceptance Criteria

1. WHEN a Bill_Record changes Status, THE System SHALL append the previous Status, the new Status, the reason, and the timestamp to the Audit_Log.
2. THE System SHALL emit a metric for uploads received, Bill_Records confirmed, Bill_Records set to Needs_Review, Bill_Records set to `failed`, Bill_Records set to `suspected_duplicate`, and Sheet_Set regenerations.
3. THE System SHALL emit the processing duration for each of the Extraction_Service, the Categorization_Service, the Aggregation_Engine, and the Sheet_Generator.
4. THE System SHALL raise an alarm when the DLQ depth exceeds 0.
5. THE System SHALL raise an alarm when the count of Bill_Records with Status `processing` older than 15 minutes exceeds 0.
6. THE API_Service SHALL return the Audit_Log entries of a Bill_Record when the owning User requests them.

## Assumptions

1. **Single consolidated CSV layout.** The Consolidated_Sheet is one CSV file, `expenses.csv`, using a `record_type` discriminator column with the values `DETAIL`, `CATEGORY_TOTAL`, `CATEGORY_DELTA`, `MONTH_TOTAL`, `GRAND_TOTAL`, `NEEDS_REVIEW`, and `SUSPECTED_DUPLICATE`, laid out as sections per Expense_Month as defined in Requirement 8. A separate CSV file set was rejected in favour of one file so that the deliverable matches the "one sheet" goal. XLSX with a summary tab and per-month tabs remains **[Optional]**.
2. **Time zone basis.** Expense_Month is evaluated in the User_Time_Zone from User_Settings, defaulting to `Asia/Kolkata` when the User has not set a value. Dates extracted without a time component are treated as midnight in the User_Time_Zone.
3. **Recurring-bill detection window.** The Recurrence_Window is the 3 Expense_Months immediately preceding the current Expense_Month, and a biller qualifies as recurring at 2 appearances within that window. This window is chosen so that recurrence is detectable after two months of use.
4. **Increase threshold.** The default Increase_Threshold is 25 percent, stored in User_Settings so that the value is configurable without a code change.
5. **Money representation.** Amounts are stored and summed as signed integer minor units, so no floating-point arithmetic occurs in aggregation. Rendering to decimal happens only in the Sheet_Generator and the Web_App.
6. **No currency conversion.** Totals are reported per currency and are never converted between currencies. Multi-currency households therefore see one Grand_Total per currency.
7. **Needs-review bills count toward totals.** A Bill_Record with Status `needs_review` is included in totals so that the monthly total is not understated while a review is pending. Suspected duplicates and failures are excluded.
8. **Deletion is a soft delete.** Bill_Records are retained with Status `deleted` for audit purposes; only the stored image is hard deleted on request.
9. **Bedrock writes prose only.** Amazon Bedrock assigns a Category and writes the Summary_Document prose. Every number that appears anywhere in the product is computed by the Aggregation_Engine in code.
10. **Single-household scale.** The deployment targets a small number of Users with at most 300 uploads per User per month, so aggregation recomputes all totals for a User on each change rather than applying incremental updates.
11. **Late-arriving bills.** A Bill_Record uploaded after its Expense_Month has been summarized updates the sheet and the stored totals immediately, and the affected Expense_Month is reported again in the next Monthly_Close_Out under a `revised prior month` section. No back-dated email is resent for the closed month.
12. **Credit card statements are single expenses.** A credit card statement is recorded as one Bill in the Category `Other` unless the User corrects the Category; itemizing statement lines into separate Bills is out of scope.
13. **Mid-month progress note.** The mid-month note in Requirement 18 criterion 7 is **[Optional]** and reuses the monthly aggregation path with no additional model invocation.

## Correctness Properties

### Aggregation Properties

1. **Totals consistency (Requirement 9).** For any set of Bill_Records, for every Expense_Month and every currency, the sum of the Category_Subtotal values equals the Month_Total exactly, and the sum of the Month_Total values across Expense_Months equals the Grand_Total exactly. Because all arithmetic uses integer minor units, the equality holds with no floating-point drift.
2. **Month assignment is a total function (Requirement 5).** For any set of Bill_Records, every non-deleted, non-failed Bill_Record is assigned exactly one Expense_Month, and no Bill_Record contributes to the Month_Total of two different Expense_Months.
3. **Partition property (Requirements 7, 9).** The multiset of `DETAIL` rows in the Consolidated_Sheet, grouped by Expense_Month, is exactly a partition of the set of Included Bill_Records: every Included Bill_Record appears in exactly one group, and no row appears that does not correspond to an Included Bill_Record.
4. **Per-currency separation (Requirement 9).** For any set of Bill_Records spanning multiple currencies, no total mixes amounts of different currencies, and the per-currency totals computed over the whole set equal the totals computed over each currency's subset independently.
5. **Month-over-month delta (Requirement 10).** For every Expense_Month, Category, and currency, the reported Category_Delta equals the current Category_Subtotal minus the preceding Category_Subtotal, with an absent subtotal treated as 0, and each delta is reported against a single currency.

### Change Properties

6. **Correction reassignment (Requirement 14).** Correcting a date or Expense_Month so that a Bill_Record moves from month A to month B decreases the Month_Total of A by exactly the Bill_Record amount, increases the Month_Total of B by exactly the Bill_Record amount, and leaves the Grand_Total for that currency unchanged.
7. **Deletion (Requirement 15).** Deleting a Bill_Record decreases the Month_Total of exactly that Bill_Record's Expense_Month and the Grand_Total of exactly that Bill_Record's currency, each by exactly the Bill_Record amount, and leaves every other Month_Total unchanged.
8. **Deletion idempotence (Requirement 15).** Deleting the same Bill_Record twice produces the same Bill_Record state and the same totals as deleting it once.
9. **Corrections win over machine values (Requirements 4, 14).** For any sequence of reprocessing runs after a Correction, every read, aggregation, and Sheet_Set generation reports the corrected value for the corrected field.

### Duplicate and Idempotence Properties

10. **Idempotent processing (Requirement 2).** For any upload event delivered N times with N ≥ 1, the resulting Bill_Record set, the totals, and the Consolidated_Sheet bytes equal the result of a single delivery. Byte-identical uploads collapse by Content_Hash and never change a total.
11. **Duplicate exclusion (Requirement 6).** For any set of Bill_Records, a Bill_Record with Status `suspected_duplicate` contributes 0 to every Category_Subtotal, Month_Total, Grand_Total, and Category_Delta while the Status remains `suspected_duplicate`. Two uploads sharing a Duplicate_Key are therefore counted once even when the image bytes differ.
12. **Duplicate resolution conservation (Requirement 6).** Resolving a suspected duplicate as a distinct Bill increases its Expense_Month total and the Grand_Total by exactly its amount; resolving it as a repeat leaves every total unchanged.

### Ordering and Serialization Properties

13. **Deterministic ordering (Requirement 8).** For any set of Bill_Records and any permutation of the order in which those Bill_Records were created, the Sheet_Generator produces byte-identical Consolidated_Sheet content.
14. **Round-trip serialization (Requirement 8).** For any set of Bill_Records, parsing the generated Consolidated_Sheet and regenerating the Consolidated_Sheet from the parsed rows produces byte-identical content, and the totals recomputed from the parsed `DETAIL` rows equal the `MONTH_TOTAL` and `GRAND_TOTAL` rows in the file. This holds for field values containing commas, double quotes, and line breaks.
15. **Recurring detection is order-independent (Requirement 11).** For any set of Bill_Records and any permutation of upload order, the Recurring_Biller set and the Anomaly_Flag set are identical.

### Model Boundary Properties

16. **Category domain membership (Requirement 4).** For any response from Amazon Bedrock, including malformed and out-of-domain responses, the Category stored on a Bill_Record is a member of the Category_Domain.
17. **Summary never contradicts the numbers (Requirement 12).** For any Aggregate_Set, every monetary figure and every percentage appearing in the published Summary_Document is drawn from that Aggregate_Set; a returned text containing a figure absent from the Aggregate_Set is discarded in favour of the template rendering.

### Robustness and Access Properties

18. **Survival of failures (Requirement 19).** For any injected failure at any pipeline step, no Bill_Record is lost: the Bill_Record ends in `processing`, `confirmed`, `needs_review`, `suspected_duplicate`, or `failed`, the previously published Consolidated_Sheet remains readable, and retrying after a partial write yields the same state as a single successful attempt.
19. **Authorization (Requirement 20).** For any pair of distinct Users and any Bill_Record, Sheet_Set, total, or Summary_Document owned by one of them, a request from the other User returns HTTP status 404 and no owned content, and no total computed for one User includes a Bill_Record of another User.
20. **Reporting period restriction (Requirement 16).** For any Reporting_Period, the totals returned equal the totals computed over exactly the Bill_Records whose Expense_Month falls inside that Reporting_Period, and the sum of the returned Month_Total values equals the returned Grand_Total.
