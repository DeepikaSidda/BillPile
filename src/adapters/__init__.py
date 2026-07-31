"""Thin, imperative AWS adapters (DynamoDB, S3, Textract, Bedrock, SES).

These modules are the only place ``boto3``/``botocore`` may appear below the
handler layer. They are integration-tested with moto.
"""
