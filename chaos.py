import os
import time
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.orm import Session


def read_sys_file(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError as exc:
        return f"unavailable ({exc})"


def parse_memory_mb(raw: str):
    if raw == "max":
        return "max"
    try:
        return round(int(raw) / (1024 * 1024), 2)
    except ValueError:
        return None


def parse_oom_kill_count(events_text: str) -> int:
    for line in events_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return int(parts[1])
            except ValueError:
                return 0
    return 0


def create_chaos_router(get_db_dep) -> APIRouter:
    chaos_router = APIRouter(tags=["System Resilience & Chaos"])

    @chaos_router.get("/health")
    def system_healthcheck(db: Session = Depends(get_db_dep)):
        # 1. Проверка доступности PostgreSQL запросом SELECT 1
        try:
            db.execute(text("SELECT 1"))
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Database unavailable: {exc}",
            )

        # 2. Считывание oom_score_adj текущего процесса из /proc/self/oom_score_adj
        oom_score_adj_raw = read_sys_file("/proc/self/oom_score_adj")
        try:
            oom_score_adj = int(oom_score_adj_raw)
        except ValueError:
            oom_score_adj = None

        # 3. Считывание текущей памяти и жесткого лимита из cgroups v2
        mem_current_raw = read_sys_file("/sys/fs/cgroup/memory.current")
        mem_max_raw = read_sys_file("/sys/fs/cgroup/memory.max")

        # 4. Парсинг счетчика oom_kill из /sys/fs/cgroup/memory.events
        mem_events_raw = read_sys_file("/sys/fs/cgroup/memory.events")
        oom_kill_count = parse_oom_kill_count(mem_events_raw)

        # 5. Возврат JSON-паспорта
        return {
            "status": "ok",
            "worker_pid": os.getpid(),
            "oom_score_adj": oom_score_adj,
            "cgroup_memory_current_mb": parse_memory_mb(mem_current_raw),
            "cgroup_memory_max_mb": parse_memory_mb(mem_max_raw),
            "cgroup_oom_kill_count": oom_kill_count,
        }

    @chaos_router.post("/chaos/deadlock")
    async def trigger_worker_deadlock():
        # Синхронный time.sleep(20) внутри async def блокирует Event Loop воркера на 20 с,
        # воркер перестает отправлять heartbeat мастеру Gunicorn, и через --timeout 10 с
        # мастер принудительно убивает этот PID сигналом SIGKILL и запускает новый воркер.
        time.sleep(20)
        return {
            "status": "survived",
            "worker_pid": os.getpid(),
        }

    @chaos_router.post("/chaos/oom")
    def trigger_memory_explosion(size_mb: int = 60):
        if size_mb < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="size_mb must be non-negative",
            )
        chunk_size = 1024 * 1024  # 1 MiB
        blocks = []
        for _ in range(size_mb):
            buf = bytearray(chunk_size)
            # Запись в каждую 4 КБ страницу гарантирует физическое выделение ОЗУ (anon-rss)
            for offset in range(0, chunk_size, 4096):
                buf[offset] = 1
            blocks.append(buf)
        time.sleep(5)
        return {
            "status": "survived",
            "allocated_mb": size_mb,
            "worker_pid": os.getpid(),
        }


    @chaos_router.get("/whoami")
    def whoami(request: Request):
        return {
            "peer_ip": request.client.host if request.client else None,
            "x_real_ip": request.headers.get("x-real-ip"),
            "x_forwarded_for": request.headers.get("x-forwarded-for"),
        }

    return chaos_router
