#!/usr/bin/env python3
import os
import sys
from pathlib import Path

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError


def load_env(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


def main() -> int:
    load_env(Path(__file__).resolve().parent.parent / ".env")
    client = boto3.client(
        "s3",
        endpoint_url=os.environ.get("S3_LOCAL_ENDPOINT", "http://127.0.0.1:9000"),
        aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"],
        region_name=os.environ.get("S3_REGION", "us-east-1"),
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )
    buckets = [
        os.environ.get("S3_BUCKET", "images-bucket"),
        os.environ.get("BACKUP_BUCKET", "db-backups"),
    ]
    for bucket in buckets:
        try:
            client.head_bucket(Bucket=bucket)
            print(f"Bucket already exists: {bucket}")
        except ClientError:
            client.create_bucket(Bucket=bucket)
            print(f"Bucket created: {bucket}")
    print("Existing buckets:", [b["Name"] for b in client.list_buckets().get("Buckets", [])])
    return 0


if __name__ == "__main__":
    sys.exit(main())
