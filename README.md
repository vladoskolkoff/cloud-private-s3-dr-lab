# Self-Hosted Resilient Cloud Stack: FastAPI + PostgreSQL + RustFS S3 + Disaster Recovery

An end-to-end, self-hosted cloud infrastructure project running on **Ubuntu 26.04 LTS** without any external cloud provider dependencies. It combines application-level resilience (`cgroups v2`, Gunicorn watchdog, OOM Killer isolation), hardened perimeter security (UFW, Nginx TLS 1.3, Fail2ban, key-only OpenSSH), a self-hosted S3-compatible object store (**RustFS**), and **automated AES-256 encrypted PostgreSQL backups with one-command Disaster Recovery** via `systemd`.

## Architecture

```text
External Client (Host / LAN)
  │
  ├── HTTPS :443 (TLS 1.3 only, SAN IP cert, server_tokens off)
  │     │
  │     ▼
  │   Nginx Reverse Proxy
  │     ├── GET/PUT /lab3-bucket/* ──► 127.0.0.1:9000 (RustFS S3 presigned URLs)
  │     ├── /chaos/*, /docs, /openapi.json ──► 403 Forbidden (127.0.0.1 only)
  │     ├── X-Forwarded-For / X-Real-IP overwritten with $remote_addr
  │     ├── Rate limiting: 5 req/s, burst 5, nodelay → 429 Too Many Requests
  │     └── /* ──► 127.0.0.1:8000 (FastAPI + Gunicorn, 3 UvicornWorkers)
  │                    ├── PostgreSQL 16 (no host port, oom_score_adj: -500)
  │                    └── RustFS S3 (http://s3:9000, db-backups bucket private)
  │
  └── SSH :22 (Key-only Ed25519, no root, no password)
        └── Fail2ban (systemd journal backend, aggressive mode, 3 fails / 5m → 2m ban)

Host Automation (systemd)
  └── lab-backup.timer (every 15m) ──► lab-backup.service ──► scripts/backup_db.sh
        └── pg_dump | gzip -9 | openssl aes-256-cbc (PBKDF2) ──► RustFS (db-backups) + SHA-256 + retention
```

## Key Features

1. **Application Resilience & Kernel Isolation (`cgroups v2`)**
   - Multi-process Gunicorn supervisor (`3` `UvicornWorker` processes, `--timeout 10`, `--max-requests 1000`, `--max-requests-jitter 100`).
   - `init: true` (`docker-init` as `PID 1`) to prevent zombie process accumulation.
   - Strict `cgroups v2` resource quotas (`cpus`, `pids_limit`, calibrated `mem_limit: 276m` / `memswap_limit: 276m` on API) and `oom_score_adj` tuning (`-500` for PostgreSQL, `-300` for S3, `+300` for API).
   - Kernel introspection & chaos endpoints (`GET /health` reading `/proc` and `/sys/fs/cgroup` directly without `psutil`, `POST /chaos/deadlock`, `POST /chaos/oom`).
   - Circular Docker JSON log rotation (`max-size: 10m`, `max-file: 3`).

2. **Perimeter Security & TLS 1.3**
   - **UFW**: `default deny incoming`, `default allow outgoing`, exposing only `22/tcp`, `80/tcp`, and `443/tcp`.
   - **Docker isolation**: PostgreSQL port `5432` is not published on the host; API (`8000`) and RustFS (`9000`, `9001`) are bound strictly to `127.0.0.1`, while preserving outbound container internet access.
   - **Nginx**: `server_tokens off`, HTTP `80 → 301 → 443` redirect, **TLS 1.3 only** with self-signed SAN certificate, `403` externally on `/chaos/*`, `/docs`, `/openapi.json`, `429` rate limiting, and `GET /whoami` verifying `X-Forwarded-For` sanitization.
   - **OpenSSH & Fail2ban**: password and `root` login disabled (`00-lab5-hardening.conf`), Ed25519 key auth only, `fail2ban` reading `systemd-journald` in `aggressive` mode.

3. **Self-Hosted S3 Storage (RustFS)**
   - Replaces external cloud S3 providers with a local S3-compatible **RustFS** container (`rustfs/rustfs:latest`).
   - Dual-client S3 design in `main.py`: `s3_internal` (`http://s3:9000`) for backend calls and `s3_public` (`https://<VM_IP>`) for generating AWS SigV4 presigned URLs routed securely through Nginx TLS 1.3.
   - Separation of buckets: `lab3-bucket` (proxied for presigned image uploads/downloads) and `db-backups` (strictly private, inaccessible externally).

4. **Automated AES-256 Encrypted Backups & Disaster Recovery**
   - `scripts/backup_db.sh`: streams `pg_dump` → `gzip -9` → `openssl enc -aes-256-cbc -pbkdf2 -iter 100000 -salt`, generates `.sha256` checksum, uploads to `db-backups`, and enforces retention (`BACKUP_RETENTION=7`).
   - `scripts/restore_db.sh`: fetches the latest (or specified) backup + checksum from S3, verifies SHA-256, decrypts, decompresses, and restores PostgreSQL with `ON_ERROR_STOP=1`.
   - `systemd/lab-backup.service` & `systemd/lab-backup.timer`: runs automatically every 15 minutes with `Persistent=true`.

## Repository Structure

```text
.
├── main.py                        # FastAPI S3 Images service (dual internal/public S3 clients)
├── chaos.py                       # /health, /whoami, /chaos/deadlock, /chaos/oom
├── Dockerfile                     # Python 3.12-slim + Gunicorn/UvicornWorker image
├── docker-compose.yml             # PostgreSQL 16 + RustFS S3 + FastAPI with cgroups limits
├── requirements.txt               # Python dependencies
├── .env.example                   # Environment variables template (no secrets)
├── .dockerignore
├── .gitignore
├── scripts/
│   ├── init_buckets.py            # Idempotent S3 bucket initialization (lab3-bucket, db-backups)
│   ├── backup_db.sh               # Streaming pg_dump + gzip + AES-256 + S3 upload + retention
│   └── restore_db.sh              # Checksum verification + decryption + PostgreSQL restore
├── systemd/
│   ├── lab-backup.service         # Oneshot systemd unit for encrypted backups
│   └── lab-backup.timer           # 15-minute persistent systemd timer
├── nginx/
│   ├── lab5.conf                  # Nginx HTTPS TLS 1.3 reverse proxy & bucket routing
│   └── security.conf              # Rate limiting zone (5 req/s, 429)
├── ssh/
│   └── 00-lab5-hardening.conf     # OpenSSH key-only hardening drop-in
└── fail2ban/
    └── jail.local                 # Fail2ban aggressive systemd jail for sshd
```

## Quick Start (Ubuntu 26.04 LTS)

1. **Create `.env` from the template and fill in strong credentials:**
   ```bash
   cp .env.example .env
   chmod 600 .env
   ```

2. **Generate the backup encryption key (kept strictly outside the repository):**
   ```bash
   sudo sh -c 'umask 077 && openssl rand -base64 32 > /etc/lab-backup.key'
   sudo chown root:root /etc/lab-backup.key
   sudo chmod 600 /etc/lab-backup.key
   ```

3. **Start the container stack and initialize S3 buckets:**
   ```bash
   docker compose up -d --build
   ./scripts/init_buckets.py
   ```

4. **Configure Nginx, TLS 1.3 SAN certificate, UFW, OpenSSH, and Fail2ban:**
   - Generate a self-signed certificate with your VM IP in SAN (`/etc/nginx/ssl/server.crt`, `server.key` with `chmod 600`).
   - Install `nginx/security.conf` → `/etc/nginx/conf.d/security.conf` and `nginx/lab5.conf` → `/etc/nginx/sites-available/lab5` (with `server_tokens off;` in `/etc/nginx/nginx.conf`).
   - Install `ssh/00-lab5-hardening.conf` → `/etc/ssh/sshd_config.d/` and `fail2ban/jail.local` → `/etc/fail2ban/jail.local`.
   - Enable UFW (`deny incoming`, allow `22/tcp`, `80/tcp`, `443/tcp`).

5. **Install and enable the automated backup timer:**
   ```bash
   sudo install -m 644 -o root -g root systemd/lab-backup.service /etc/systemd/system/
   sudo install -m 644 -o root -g root systemd/lab-backup.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now lab-backup.timer
   ```

## Verification & Disaster Recovery Demo

```bash
# 1. Trigger an immediate encrypted backup and inspect logs/timer
sudo systemctl start lab-backup.service
sudo journalctl -u lab-backup.service -n 20 --no-pager
systemctl list-timers lab-backup.timer

# 2. Simulate a catastrophic database loss
docker compose exec -T db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "DROP TABLE images;"
curl -k -i https://127.0.0.1/images   # returns 500 Internal Server Error

# 3. Recover from the latest encrypted S3 backup
sudo ./scripts/restore_db.sh
curl -k -s https://127.0.0.1/images   # returns 200 OK with restored records
```
