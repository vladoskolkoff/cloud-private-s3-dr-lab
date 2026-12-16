#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/ubuntu/cloud-final-project}"
ENV_FILE="${PROJECT_DIR}/.env"
KEY_FILE="${BACKUP_KEY_FILE:-/etc/cloud-final-backup.key}"
TARGET_KEY="${1:-}"

if [[ ! -f "$ENV_FILE" ]]; then
  echo "ERROR: .env not found at $ENV_FILE" >&2
  exit 1
fi
if [[ ! -r "$KEY_FILE" ]]; then
  echo "ERROR: Encryption key not readable at $KEY_FILE (run as root)" >&2
  exit 1
fi

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

BACKUP_BUCKET="${BACKUP_BUCKET:-db-backups}"
S3_LOCAL_ENDPOINT="${S3_LOCAL_ENDPOINT:-http://127.0.0.1:9000}"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

export BACKUP_BUCKET S3_LOCAL_ENDPOINT TMP_DIR TARGET_KEY
RESOLVED_KEY="$(python3 - <<'PY'
import os
import sys
import boto3
from botocore.config import Config

bucket = os.environ["BACKUP_BUCKET"]
tmp_dir = os.environ["TMP_DIR"]
target = os.environ.get("TARGET_KEY", "").strip()

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["S3_LOCAL_ENDPOINT"],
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

if not target:
    resp = s3.list_objects_v2(Bucket=bucket, Prefix="backup_")
    keys = sorted(
        obj["Key"]
        for obj in resp.get("Contents", [])
        if obj["Key"].endswith(".sql.gz.enc")
    )
    if not keys:
        print("ERROR: No backups found in bucket", bucket, file=sys.stderr)
        sys.exit(1)
    target = keys[-1]

enc_path = os.path.join(tmp_dir, os.path.basename(target))
sha_path = enc_path + ".sha256"
s3.download_file(bucket, target, enc_path)
s3.download_file(bucket, target + ".sha256", sha_path)
print(os.path.basename(target))
PY
)"

echo "[1/3] Verifying SHA-256 checksum for ${RESOLVED_KEY}..."
(cd "$TMP_DIR" && sha256sum -c "${RESOLVED_KEY}.sha256")

echo "[2/3] Decrypting (AES-256-CBC) and restoring into PostgreSQL '${POSTGRES_DB}'..."
openssl enc -d -aes-256-cbc -pbkdf2 -iter 100000 -pass "file:${KEY_FILE}" -in "${TMP_DIR}/${RESOLVED_KEY}" \
  | gunzip \
  | docker compose -f "${PROJECT_DIR}/docker-compose.yml" exec -T db \
      psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" >/dev/null

echo "[3/3] Verifying restored rows in 'images' table..."
ROW_COUNT="$(docker compose -f "${PROJECT_DIR}/docker-compose.yml" exec -T db \
  psql -tAc "SELECT count(*) FROM images;" -U "${POSTGRES_USER}" -d "${POSTGRES_DB}")"
echo "Disaster Recovery complete! Restored from ${RESOLVED_KEY}. Rows in images: ${ROW_COUNT}"
