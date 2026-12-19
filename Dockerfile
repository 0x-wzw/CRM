FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PATH=/app/.venv/bin:$PATH \
    CRM_MCP_PORT=8765

# python:*-slim already ships ca-certificates; no apt layer needed.
RUN pip install --no-cache-dir uv==0.11.21

WORKDIR /app

# Resolve dependencies from the committed lockfile first (best layer caching).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

COPY src/ ./src/
COPY migrations/ ./migrations/
COPY scripts/ ./scripts/
COPY docker/entrypoint.sh ./docker/entrypoint.sh

RUN chmod +x /app/docker/entrypoint.sh \
    && useradd -m -u 10001 cirm \
    && chown -R cirm:cirm /app

USER cirm

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import socket; s=socket.create_connection(('127.0.0.1', 8765), 2); s.close()" || exit 1

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["python", "scripts/cirm_http.py"]
