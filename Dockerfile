FROM python:3.12.16-alpine@sha256:bc21b0346f531d55bcf3759f1f03df668fa0f0ba6bb1f5fa50f395f9dd680ea7 AS builder

RUN apk upgrade --no-cache

COPY requirements.txt /tmp/requirements.txt

RUN pip install --no-cache-dir --no-deps --prefix=/install -r /tmp/requirements.txt


FROM python:3.12.16-alpine@sha256:bc21b0346f531d55bcf3759f1f03df668fa0f0ba6bb1f5fa50f395f9dd680ea7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    HOST=0.0.0.0 \
    PORT=3000 \
    DB_PATH=/app/data/telemetry.db \
    STATIC_DIR=/app/client

WORKDIR /app

RUN apk upgrade --no-cache \
    && rm -rf /usr/local/lib/python3.12/site-packages/pip* \
              /usr/local/bin/pip* \
              /usr/local/lib/python3.12/ensurepip \
    && addgroup -g 10001 -S appgroup \
    && adduser -u 10001 -S appuser -G appgroup \
    && mkdir -p /app/data \
    && chown -R appuser:appgroup /app

COPY --from=builder /install/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY pyproject.toml README.md requirements.txt /app/
COPY src/ /app/src/
COPY client/ /app/client/

RUN chown -R appuser:appgroup /app

USER appuser

EXPOSE 3000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python3", "-m", "pwa_heizung.healthcheck"]

CMD ["python3", "-m", "pwa_heizung.server"]

