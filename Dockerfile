FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BID_AGENT_DATA_DIR=/var/lib/bid-agent

WORKDIR /app

# Install dependency metadata first so layer caching survives source-only changes.
COPY pyproject.toml README.md ./
COPY agents ./agents
COPY api ./api
COPY application ./application
COPY cli ./cli
COPY domain ./domain
COPY evaluation ./evaluation
COPY infrastructure ./infrastructure
COPY providers ./providers
COPY workflow ./workflow

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 bidagent \
    && mkdir -p "$BID_AGENT_DATA_DIR" \
    && chown -R bidagent:bidagent "$BID_AGENT_DATA_DIR" /app

USER bidagent

EXPOSE 8000

# Default to the API role. The worker and migration roles override this command.
CMD ["python", "-m", "uvicorn", "api.launch:create_deployment_app", "--factory", \
     "--host", "0.0.0.0", "--port", "8000"]
