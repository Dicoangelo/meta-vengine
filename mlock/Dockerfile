FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN groupadd --system --gid 10001 mlock \
    && useradd --system --uid 10001 --gid 10001 --home-dir /data --no-create-home --shell /usr/sbin/nologin mlock \
    && mkdir -p /data \
    && chown -R 10001:10001 /data

COPY pyproject.toml LICENSE ./
COPY mlock ./mlock

RUN pip install --no-cache-dir --no-deps . \
    && rm -rf /root/.cache

USER 10001:10001

VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; r = urllib.request.urlopen('http://127.0.0.1:8787/_mlock/health', timeout=3); raise SystemExit(0 if r.status == 200 else 1)"]

ENTRYPOINT ["mlock"]
CMD ["serve", "--host", "0.0.0.0", "--port", "8787", "--mode", "shadow", "--vault-db", "/data/vault.db"]
