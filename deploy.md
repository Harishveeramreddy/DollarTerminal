# Deploy OpenBull on Render

This deployment runs the React frontend, FastAPI backend, strategy WebSocket, and market-data WebSocket behind one Render URL. Render Postgres and Render Key Value provide the database and Redis-compatible cache.

## Important production note

The included `render.yaml` uses free plans to make the first deployment simple. A free web service can sleep when idle and has limited CPU/RAM. Free Render Postgres databases also expire after the provider's current free retention period. These plans are not suitable for unattended live trading, continuous broker WebSockets, scheduled exits, or durable production data. Upgrade the web service and database before relying on the deployment for live orders.

## Files used by Render

- `Dockerfile`: builds the Vite frontend and Python backend into one image.
- `docker/nginx.conf.template`: serves the SPA and proxies HTTP/WebSocket traffic.
- `docker/start.sh`: runs migrations, FastAPI, and Nginx.
- `render.yaml`: creates the web service, PostgreSQL database, and Key Value service.
- `.dockerignore`: keeps local secrets and build artifacts out of the image.

## 1. Push the project to GitHub

Create a GitHub repository, then commit and push this project. Do not commit `.env`; Render supplies production environment variables separately.

```bash
git add Dockerfile .dockerignore docker render.yaml deploy.md backend/config.py backend/routers/websocket.py
git commit -m "Add Render deployment configuration"
git push origin main
```

If your default branch is not `main`, push the branch you intend to deploy.

## 2. Create the Render Blueprint

1. Sign in at <https://dashboard.render.com>.
2. Click **New** and select **Blueprint**.
3. Connect GitHub and select this repository.
4. Confirm that Render found the root `render.yaml` file.
5. Review the resources: `openbull`, `openbull-db`, and `openbull-redis`.
6. Click **Apply** or **Deploy Blueprint**.
7. Wait for the Docker build and first deployment to finish. The startup script automatically runs `python migrate_all.py` before starting the application.

All resources are configured in the Singapore region. Change every `region` value together before the first deployment if another region is preferable.

## 3. Record the application URL

Open the `openbull` web service in Render. Its URL will resemble:

```text
https://openbull.onrender.com
```

If Render adds a suffix because the service name is already used, always use the exact URL shown in the dashboard.

The startup script derives `FRONTEND_URL` and `CORS_ORIGINS` from Render's hostname automatically. `COOKIE_SECURE=true` is already configured for HTTPS.

## 4. Verify the deployment

Open these URLs:

```text
https://YOUR-SERVICE.onrender.com/health
https://YOUR-SERVICE.onrender.com/
```

The health endpoint should return JSON containing `"status":"ok"`. The root URL should show the OpenBull setup or login page.

In **Render Dashboard > openbull > Logs**, confirm that:

1. Database migrations completed with `All migrations applied`.
2. Uvicorn started on `127.0.0.1:8000`.
3. The application health check passes.

## 5. Create the first account

1. Visit `https://YOUR-SERVICE.onrender.com/setup`.
2. Create the initial administrator account.
3. Sign in and create an API key when prompted by features that require one.

## 6. Configure broker callback URLs

Add the production callback URL in each broker's developer console before starting OAuth. Use only the brokers you need:

```text
Upstox:  https://YOUR-SERVICE.onrender.com/upstox/callback
Zerodha: https://YOUR-SERVICE.onrender.com/zerodha/callback
Fyers:   https://YOUR-SERVICE.onrender.com/fyers/callback
Dhan:    https://YOUR-SERVICE.onrender.com/dhan/callback
```

Angel One uses the application's credential/login flow rather than an OAuth GET callback.

Then open **Broker Config** in OpenBull, enter the broker credentials, and ensure any configured redirect URL exactly matches the corresponding HTTPS callback above. Broker portals commonly reject even a trailing-slash mismatch.

## 7. Optional custom domain

1. Open **Render Dashboard > openbull > Settings > Custom Domains**.
2. Add the domain and create the DNS records Render displays.
3. After HTTPS is active, set these environment variables on the `openbull` service:

```text
FRONTEND_URL=https://trade.example.com
CORS_ORIGINS=https://trade.example.com
```

4. Update every broker callback URL to use the custom domain.
5. Trigger **Manual Deploy > Deploy latest commit**.

## 8. Update the application

Push changes to the connected branch. `autoDeployTrigger: commit` causes Render to rebuild and deploy automatically:

```bash
git push origin main
```

Every new container startup reruns the idempotent migration script.

## 9. Roll back a failed release

1. Open **Render Dashboard > openbull > Deploys**.
2. Select the last working deploy.
3. Choose **Rollback** or **Redeploy**.
4. Check `/health` and the service logs after the rollback.

Database schema changes are not automatically reversed by an application rollback. Take a database backup before deploying destructive migrations.

## Troubleshooting

### Build runs out of memory

The frontend includes Plotly and the complete image can be demanding to build. Upgrade the web service/build resources if the free builder cannot complete `npm run build`.

### Application repeatedly restarts

Check the first exception in the Render logs. Common causes are database connection failures or migration errors. The Blueprint injects `DATABASE_URL` and `REDIS_URL`; do not replace them with localhost URLs.

### Login succeeds but the browser immediately logs out

Confirm the site is being opened over HTTPS and `COOKIE_SECURE` is `true`. For a custom domain, verify `FRONTEND_URL` and `CORS_ORIGINS` use that exact origin.

### Market data WebSocket does not connect

Keep `WEBSOCKET_URL=/market-ws`. Nginx converts that same-origin path into the public `wss://` URL and proxies it to the internal WebSocket server on port 8765.

### Broker OAuth reports an invalid redirect URI

Compare the broker portal callback and OpenBull broker configuration character by character. They must use the current Render/custom hostname, HTTPS, the correct broker path, and the same trailing-slash form.
