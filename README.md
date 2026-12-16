# Self-Hosted Resilient Cloud Stack: FastAPI + PostgreSQL 17 + RustFS S3 + Disaster Recovery

An end-to-end, self-hosted cloud infrastructure project running on **Ubuntu 26.04 LTS** without external cloud provider dependencies. It combines modern Python 3.13 application resilience (`cgroups v2`, Gunicorn + `uvicorn-worker`, non-root container execution), hardened perimeter security (UFW, Nginx TLS 1.3, Fail2ban, key-only OpenSSH), a self-hosted S3-compatible object store (**RustFS**), and **automated AES-256 encrypted PostgreSQL backups with one-command Disaster Recovery** via `systemd`.

## Architecture

```text
External Client (Host / LAN)
  │
  ├── HTTPS :443 (TLS 1.3 only, SAN IP cert, server_tokens off)
  │     │
  │     ▼
  │   Nginx Reverse Proxy
  │     ├── GET/PUT /images-bucket/* ──► 127.0.0.1:9000 (RustFS S3 presigned URLs)
  │     ├── /chaos/*, /docs, /openapi.json ──► 403 Forbidden (127.0.0.1 only)
  │     ├── X-Forwarded-For / X-Real-IP overwritten with $remote_addr
  │     ├── Rate limiting: 5 req/s, burst 5, nodelay → 429 Too Many Requests
  │     └── /* ──► 127.0.0.1:8000 (FastAPI + Gunicorn + uvicorn-worker, UID 10001)
  │                    ├── PostgreSQL 17 (no host port, psycopg v3, oom_score_adj: -500)
  │                    └── RustFS S3 (http://s3:9000, db-backups bucket private)
  │
  └── SSH :22 (Key-only Ed25519, no root, no password)
        └── Fail2ban (systemd journal backend, aggressive mode, 3 fails / 5m → 2m ban)

Host Automation (systemd)
  └── cloud-final-backup.timer (every 15m) ──► cloud-final-backup.service ──► scripts/backup_db.sh
        └── pg_dump | gzip -9 | openssl aes-256-cbc (PBKDF2) ──► RustFS (db-backups) + SHA-256 + retention
```

## Modern Stack & Security Practices

1. **Modern Runtime & Dependencies**
   - **Python 3.13** (`python:3.13-slim`) & **PostgreSQL 17** (`postgres:17-alpine`).
   - **`uvicorn-worker`** (`uvicorn_worker.UvicornWorker`) instead of the deprecated `uvicorn.workers.UvicornWorker`.
   - **`psycopg` v3** (`postgresql+psycopg://`) with SQLAlchemy 2.1 `pool_pre_ping=True` and `pool_use_lifo=True`.
   - **`boto3` >= 1.37** configured with `request_checksum_calculation="when_required"` and `response_checksum_validation="when_required"` for full S3-compatible presigned URL interoperability with RustFS.

2. **Container Hardening & Kernel Isolation (`cgroups v2`)**
   - API runs as unprivileged **`appuser` (UID `10001`)** with `cap_drop: [ALL]` and `no-new-privileges:true`.
   - Multi-process Gunicorn supervisor (`3` workers, `--timeout 10`, `--max-requests 1000`, `--max-requests-jitter 100`) + `init: true`.
   - Calibrated `cgroups v2` limits (`cpus`, `pids_limit`, `mem_limit: 300m` / `memswap_limit: 300m` on API) and `oom_score_adj` (`-500` PostgreSQL, `-300` RustFS, `+300` API).
   - Kernel introspection & chaos endpoints (`GET /health` via `/proc` and `/sys/fs/cgroup`, `POST /chaos/deadlock`, `POST /chaos/oom`).

3. **Perimeter Security & TLS 1.3**
   - **UFW**: `default deny incoming`, `default allow outgoing`, allowing only `22/tcp`, `80/tcp`, and `443/tcp`.
   - **Docker isolation**: PostgreSQL `5432` is never published on the host; API (`8000`) and RustFS (`9000`, `9001`) bind strictly to `127.0.0.1` while preserving container outbound internet access.
   - **Nginx**: `server_tokens off`, HTTP `80 → 301 → 443`, **TLS 1.3 only** with self-signed SAN cert, `403` externally on `/chaos/*`, `/docs`, `/openapi.json`, `429` rate limiting, and `GET /whoami` verifying `X-Forwarded-For` sanitization.
   - **OpenSSH & Fail2ban**: password and `root` login disabled (`00-lab5-hardening.conf`), Ed25519 key auth only, `fail2ban` reading `systemd-journald` in `aggressive` mode.

4. **Self-Hosted S3 (RustFS) & Automated Encrypted Backups**
   - Dual-client S3 pattern (`s3_internal` via `http://s3:9000` and `s3_public` via `https://<VM_IP>`) routing presigned image uploads/downloads through Nginx TLS 1.3 (`/images-bucket/*`), while keeping `db-backups` private.
   - `scripts/backup_db.sh`: streams `pg_dump` → `gzip -9` → `openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt`, writes `.sha256`, uploads to `db-backups`, and enforces retention (`BACKUP_RETENTION=7`).
   - `scripts/restore_db.sh`: verifies `.sha256`, decrypts, decompresses, and restores PostgreSQL (`ON_ERROR_STOP=1`).
   - `systemd/cloud-final-backup.service` & `systemd/cloud-final-backup.timer`: runs every 15 minutes with `Persistent=true`.

## Repository Structure

```text
.
├── main.py                              # FastAPI S3 Images service (psycopg3, dual S3 clients)
├── chaos.py                             # /health, /whoami, /chaos/deadlock, /chaos/oom
├── Dockerfile                           # Python 3.13-slim, non-root appuser, uvicorn-worker
├── docker-compose.yml                   # PostgreSQL 17 + RustFS S3 + hardened FastAPI
├── requirements.txt                     # Pinned Python dependencies
├── .env.example                         # Environment template (no secrets)
├── .dockerignore
├── .gitignore
├── scripts/
│   ├── init_buckets.py                  # Idempotent S3 bucket initialization
│   ├── backup_db.sh                     # Streaming pg_dump + gzip + AES-256 + S3 upload + retention
│   └── restore_db.sh                    # Checksum verification + decryption + PostgreSQL restore
├── systemd/
│   ├── cloud-final-backup.service       # Oneshot systemd unit for encrypted backups
│   └── cloud-final-backup.timer         # 15-minute persistent systemd timer
├── nginx/
│   ├── cloud-final.conf                 # Nginx HTTPS TLS 1.3 reverse proxy & bucket routing
│   └── security.conf                    # Rate limiting zone (5 req/s, 429)
├── ssh/
│   └── 00-lab5-hardening.conf           # OpenSSH key-only hardening drop-in
└── fail2ban/
    └── jail.local                       # Fail2ban aggressive systemd jail for sshd
```

## Quick Start (Ubuntu 26.04 LTS)

1. **Create `.env` from template and generate strong secrets:**
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

2. **Generate the backup encryption key outside the repository:**
   ```bash
   sudo sh -c 'umask 077 && openssl rand -base64 32 > /etc/cloud-final-backup.key'
   sudo chown root:root /etc/cloud-final-backup.key
   sudo chmod 600 /etc/cloud-final-backup.key
   ```

3. **Start the stack and initialize buckets:**
   ```bash
   docker compose up -d --build
   ./scripts/init_buckets.py
   ```

4. **Install Nginx, TLS 1.3 SAN cert, UFW, OpenSSH, Fail2ban, and systemd timer:**
   ```bash
   sudo install -m 644 -o root -g root systemd/cloud-final-backup.service /etc/systemd/system/
   sudo install -m 644 -o root -g root systemd/cloud-final-backup.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now cloud-final-backup.timer
   ```

## Verification & Disaster Recovery Demo

```bash
# 1. Trigger an immediate encrypted backup and inspect logs/timer
sudo systemctl start cloud-final-backup.service
sudo journalctl -u cloud-final-backup.service -n 20 --no-pager
systemctl list-timers cloud-final-backup.timer

# 2. Simulate a catastrophic database loss
source .env
docker compose exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "DROP TABLE images;"
curl -k -i https://127.0.0.1/images   # returns 500 Internal Server Error

# 3. Recover from the latest encrypted S3 backup
sudo ./scripts/restore_db.sh
curl -k -s https://127.0.0.1/images   # returns 200 OK with restored records
```
