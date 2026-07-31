"""Pure domain logic for the receipt-to-spreadsheet feature.

Modules in this package MUST NOT import ``boto3`` or ``botocore``. All money,
month, ordering, duplicate, and status decisions live here and are exercised by
unit and property-based tests over in-memory data. See design.md, "Module
boundaries".
"""
