#!/usr/bin/env bash
set -Eeuo pipefail

export PORT="${PORT:-10000}"
export BACKEND_HOST="127.0.0.1"
export BACKEND_PORT="8000"
export WEBSOCKET_HOST="127.0.0.1"
export WEBSOCKET_PORT="8765"
export WEBSOCKET_URL="${WEBSOCKET_URL:-/market-ws}"

if [[ -n "${RENDER_EXTERNAL_HOSTNAME:-}" ]]; then
    export FRONTEND_URL="${FRONTEND_URL:-https://${RENDER_EXTERNAL_HOSTNAME}}"
    export CORS_ORIGINS="${CORS_ORIGINS:-https://${RENDER_EXTERNAL_HOSTNAME}}"
fi

envsubst '${PORT}' < /app/docker/nginx.conf.template > /tmp/nginx.conf

python migrate_all.py

uvicorn backend.main:app \
    --host "$BACKEND_HOST" \
    --port "$BACKEND_PORT" \
    --proxy-headers \
    --forwarded-allow-ips='*' &
backend_pid=$!

nginx -c /tmp/nginx.conf -g 'daemon off;' &
nginx_pid=$!

shutdown() {
    kill -TERM "$backend_pid" "$nginx_pid" 2>/dev/null || true
    wait "$backend_pid" "$nginx_pid" 2>/dev/null || true
}
trap shutdown EXIT INT TERM

wait -n "$backend_pid" "$nginx_pid"
