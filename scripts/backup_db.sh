#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/ubuntu/cloud-final-project}"
ENV_FILE="${PROJECT_DIR}/.env"
KEY_FILE="${BACKUP_KEY_FILE:-/etc/cloud-final-backup.key}"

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
BACKUP_RETENTION="${BACKUP_RETENTION:-7}"
S3_LOCAL_ENDPOINT="${S3_LOCAL_ENDPOINT:-http://127.0.0.1:9000}"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

STAMP="$(date -u +%Y-%m-%d_%H-%M-%S)"
FILENAME="backup_${STAMP}.sql.gz.enc"
OUT_FILE="${TMP_DIR}/${FILENAME}"

echo "[1/4] Dumping PostgreSQL database '${POSTGRES_DB}', compressing and encrypting (AES-256-CBC)..."
docker compose -f "${PROJECT_DIR}/docker-compose.yml" exec -T db \
  pg_dump -U "${POSTGRES_USER}" -d "${POSTGRES_DB}" --clean --if-exists --no-owner \
  | gzip -9 \
  | openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt -pass "file:${KEY_FILE}" -out "$OUT_FILE"

(cd "$TMP_DIR" && sha256sum "$FILENAME" > "${FILENAME}.sha256")
SHA256_VAL="$(awk '{print $1}' "${OUT_FILE}.sha256")"
SIZE_BYTES="$(stat -c%s "$OUT_FILE")"

echo "[2/4] Uploading ${FILENAME} (${SIZE_BYTES} bytes) and SHA-256 to S3 bucket '${BACKUP_BUCKET}'..."
export BACKUP_BUCKET BACKUP_RETENTION S3_LOCAL_ENDPOINT OUT_FILE FILENAME
python3 - <<'PY'
import os
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

bucket = os.environ["BACKUP_BUCKET"]
retention = int(os.environ["BACKUP_RETENTION"])
out_file = os.environ["OUT_FILE"]
filename = os.environ["FILENAME"]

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

try:
    s3.head_bucket(Bucket=bucket)
except ClientError:
    s3.create_bucket(Bucket=bucket)

s3.upload_file(out_file, bucket, filename)
s3.upload_file(out_file + ".sha256", bucket, filename + ".sha256")

print("[3/4] Enforcing retention policy (keep last", retention, "backups)...")
resp = s3.list_objects_v2(Bucket=bucket, Prefix="backup_")
keys = sorted(
    obj["Key"]
    for obj in resp.get("Contents", [])
    if obj["Key"].endswith(".sql.gz.enc")
)

if len(keys) > retention:
    to_delete = keys[:-retention]
    for old_key in to_delete:
        s3.delete_object(Bucket=bucket, Key=old_key)
        s3.delete_object(Bucket=bucket, Key=old_key + ".sha256")
        print("Deleted expired backup:", old_key)

remaining = len(keys) if len(keys) <= retention else retention
print(f"[4/4] Backup complete: key={filename}, size={os.path.getsize(out_file)}B, retained={remaining}")
PY
echo "SHA-256: ${SHA256_VAL}"
