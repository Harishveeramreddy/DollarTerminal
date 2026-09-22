# OpenBull — Setup and Run

Local setup for the backend (FastAPI) and frontend (Vite + React).

## Prerequisites

| Tool | Version | Notes |
|------|---------|--------|
| Python | 3.12+ | On Windows use `py` if `python` is not on PATH |
| [uv](https://docs.astral.sh/uv/) | latest | `py -m pip install uv` or see [uv install](https://docs.astral.sh/uv/getting-started/installation/) |
| Node.js | **20.19+** or **22.12+** | Vite 8 will not start on older 22.x (e.g. 22.7) |
| PostgreSQL | 15+ | Create database `openbull` |
| Redis | 7+ | Default `redis://127.0.0.1:6379/0` |

## 1. Configure environment

From the repo root:

```bash
cp .env.example .env
```

PowerShell:

```powershell
Copy-Item .env.example .env
```

Generate two secrets and put them in `.env`:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Windows:

```powershell
py -c "import secrets; print(secrets.token_hex(32))"
```

Run twice. Set the first value as `APP_SECRET_KEY` and the second as `ENCRYPTION_PEPPER`.

Match `DATABASE_URL` to your Postgres user, password, host, and port. Default:

```
postgresql+asyncpg://postgres:123456@localhost:5432/openbull
```

Create the database if it does not exist:

```bash
psql -U postgres -c "CREATE DATABASE openbull"
```

Start Redis and confirm it is reachable at `REDIS_URL`.

## 2. Install dependencies

**Backend** (repo root):

```bash
uv sync
uv run migrate_all.py
```

`migrate_all.py` is idempotent — safe to re-run. `uv sync` installs TA-Lib (binary wheels include the C library). Python strategies use it through `ctx.ema` / `ctx.talib.RSI` — they cannot `import talib`.

**Frontend:**

```bash
cd frontend
npm install
```

If `npm run dev` fails with a missing `@rolldown/binding-win32-x64-msvc` (or similar) after a Node upgrade, run `npm install` again with the new Node on PATH.

## 3. Run backend and frontend

Use two terminals.

**Backend** (repo root):

```bash
uv run uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload
```

- API: http://127.0.0.1:8000
- Health: http://127.0.0.1:8000/health
- WebSocket proxy: `ws://127.0.0.1:8765` (starts with the backend)

**Frontend:**

```bash
cd frontend
npm run dev
```

- App: http://127.0.0.1:5173

Vite binds to IPv4 `127.0.0.1` only and proxies `/api`, `/auth`, `/web`, `/upstox`, `/zerodha`, `/health`, and `/ws` to the backend.

## 4. First visit

1. Open http://127.0.0.1:5173
2. Create the admin account at `/setup`
3. Log in
4. Add broker credentials at `/broker/config`
5. Connect the broker at `/broker/select`

### Upstox callback URL

Register this **exact** value in the Upstox developer app **and** in OpenBull broker config:

```
http://127.0.0.1:8000/upstox/callback
```

Do not open that URL in the browser yourself. It is an API callback. After you start login from **Broker Select**, Upstox redirects here with a `code`, and OpenBull then sends you to the dashboard.

Zerodha uses `http://127.0.0.1:8000/zerodha/callback` the same way.

## Ports

| Service | Port |
|---------|------|
| Frontend (Vite) | 5173 |
| Backend (FastAPI) | 8000 |
| WebSocket proxy | 8765 |
| PostgreSQL | 5432 (or whatever is in `DATABASE_URL`) |
| Redis | 6379 |
| ZeroMQ bus | 5555 |
