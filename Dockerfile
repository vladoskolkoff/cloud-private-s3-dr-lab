FROM python:3.13-slim

WORKDIR /srv

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --shell /usr/sbin/nologin --create-home appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=10001:10001 main.py chaos.py ./

USER 10001:10001

CMD ["gunicorn", "main:app", "-k", "uvicorn_worker.UvicornWorker", "--workers", "3", "--bind", "0.0.0.0:8000", "--timeout", "10", "--max-requests", "1000", "--max-requests-jitter", "100"]
