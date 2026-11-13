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

# QuotaGuard is selective. The URL stays in QUOTAGUARDSTATIC_URL and is not
# exported as HTTP_PROXY, so Postgres, Redis, and other clients keep
# Render's normal path. Broker HTTP and WebSocket clients read it themselves.
# https://render.com/docs/quotaguard
if [[ -n "${QUOTAGUARDSTATIC_URL:-}" ]]; then
    echo "QUOTAGUARDSTATIC_URL is set; broker clients will use QuotaGuard"
fi

envsubst '${PORT}' < /app/docker/nginx.conf.template > /tmp/nginx.conf

python migrate_all.py

uvicorn backend.main:app \
    --host "$BACKEND_HOST" \
    --port "$BACKEND_PORT" \
    --proxy-headers \
    --forwarded-allow-ips='*' &
backend_pid=$!

# Nginx is the public port. Wait until the API is accepting connections so
# Render's first /health probe is not proxied into a closed port.
ready=0
for _ in $(seq 1 180); do
    if ! kill -0 "$backend_pid" 2>/dev/null; then
        echo "backend exited before listening on ${BACKEND_HOST}:${BACKEND_PORT}" >&2
        exit 1
    fi
    if (echo >/dev/tcp/"${BACKEND_HOST}"/"${BACKEND_PORT}") 2>/dev/null; then
        ready=1
        break
    fi
    sleep 0.25
done
if [[ "$ready" -ne 1 ]]; then
    echo "backend did not listen on ${BACKEND_HOST}:${BACKEND_PORT}" >&2
    exit 1
fi

nginx -c /tmp/nginx.conf -g 'daemon off;' &
nginx_pid=$!

shutdown() {
    kill -TERM "$backend_pid" "$nginx_pid" 2>/dev/null || true
    wait "$backend_pid" "$nginx_pid" 2>/dev/null || true
}
trap shutdown EXIT INT TERM

wait -n "$backend_pid" "$nginx_pid"
