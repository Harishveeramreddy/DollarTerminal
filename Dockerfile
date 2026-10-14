# syntax=docker/dockerfile:1

FROM node:22-bookworm-slim AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS backend-build
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim-bookworm AS runtime
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=10000

RUN apt-get update \
    && apt-get install --no-install-recommends -y nginx gettext-base ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 openbull \
    && mkdir -p /var/cache/nginx \
    && chown -R openbull:openbull /var/cache/nginx /var/lib/nginx /var/log/nginx /usr/share/nginx/html

WORKDIR /app
COPY --from=backend-build /app/.venv /app/.venv
COPY backend ./backend
COPY alembic ./alembic
COPY alembic.ini migrate_all.py ./
COPY --from=frontend-build /app/frontend/dist /usr/share/nginx/html
COPY docker/nginx.conf.template /app/docker/nginx.conf.template
COPY docker/start.sh /app/docker/start.sh
RUN chmod 0555 /app/docker/start.sh \
    && mkdir -p /app/tmp \
    && chown openbull:openbull /app/tmp

EXPOSE 10000
USER openbull
CMD ["/app/docker/start.sh"]
