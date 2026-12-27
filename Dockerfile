FROM node:22-slim AS frontend

WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        git \
        ripgrep \
        curl \
        openssh-client \
        ca-certificates \
        tini \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

RUN groupadd --gid 1000 flotilla \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash flotilla \
    && mkdir -p /app /app/state /workspaces \
    && chown -R flotilla:flotilla /app /app/state /workspaces

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY flotilla/ ./flotilla/
COPY prompts/ ./prompts/
COPY bin/ ./bin/
COPY --from=frontend /build/frontend/dist ./frontend/dist

RUN uv sync --frozen --no-dev \
    && rm -rf /root/.cache/uv \
    && chown -R flotilla:flotilla /app /app/state /workspaces

USER flotilla

ENV FLOTILLA_HOME=/app \
    FLOTILLA_BIND=0.0.0.0 \
    FLOTILLA_PORT=8005

EXPOSE 8005

ENTRYPOINT ["tini", "--"]
CMD ["uv", "run", "--no-sync", "flotilla", "serve"]
