# ITS Backend — FastAPI & MongoDB (Motor)

Asynchronous REST, WebSocket, and Server-Sent Events (SSE) API for the Intelligent Transportation Systems (ITS) platform.

## Stack
- **FastAPI** — async Python web framework
- **Motor / PyMongo** — async MongoDB driver (falls back automatically to `mongomock-motor` in-memory engine when local MongoDB is offline)
- **Uvicorn** — ASGI server supporting HTTP, WebSockets (`/api/incidents/ws`), and SSE (`/api/incidents/stream`)
- **HTTPX & Pillow** — non-blocking HTTP I/O (`httpx.AsyncClient` / threadpool offloading), image EXIF stripping, and downscaling
- **PyWebPush / PyVAPID** — browser Web Push notifications with action buttons

## Quick Start

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux/macOS

# 2. Install backend dependencies
pip install -r backend/requirements.txt

# 3. Start the API server (seeds initial data and creates MongoDB indexes on startup)
uvicorn backend.main:app --reload --port 8000

# 4. In a separate terminal, start the Vite frontend dev server
npm run dev
```

The Vite dev server proxies `/api/*` to `http://127.0.0.1:8000/api/*`.

## API Docs

Visit `http://127.0.0.1:8000/docs` for the interactive Swagger UI.

## Key Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/auth/register` & `/api/auth/login` | Citizen registration and login (rate-limited) |
| POST | `/api/auth/verify-authority` & `/api/auth/authority-login` | Official portal verification/login (rate-limited) |
| GET | `/api/incidents` | List active incidents (category + geo-radius filtered) |
| POST | `/api/incidents` | Create or corroborate incident within 100m (rate-limited, EXIF-stripped) |
| GET | `/api/incidents/{id}` | Incident detail + lazy expiration + audit timeline |
| PATCH | `/api/incidents/{id}/resolution` | Official status update, audit log, and clearance proof photo |
| POST | `/api/incidents/{id}/verify` | Crowd verification (`confirm`, `contradict`, `resolve`) + consensus resolution |
| GET | `/api/incidents/stats/summary` | Live dashboard statistics |
| GET | `/api/incidents/analytics/hotspots` | City-agnostic dynamic spatial corridor clustering & trends |
| GET | `/api/incidents/ws` & `/api/incidents/stream` | Real-time WebSocket & SSE feeds |
| GET | `/api/location/search` & `/api/location/reverse` | Async Nominatim geocoding with server TTL cache |
| GET | `/api/users/me` | Authenticated user profile, reliability score, and activity |
| POST | `/api/notifications/subscribe` | Save browser Web Push subscription |
| GET | `/api/health` | Service health check |

## Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `MONGO_URI` | `mongodb://localhost:27017` | MongoDB Atlas / local connection URI |
| `MONGO_DB` | `its_db` | Target MongoDB database name |
| `GEMINI_API_KEY` | *(optional)* | Enables Gemini Multimodal Vision checks on incident media (falls back to Pillow heuristics) |
| `FRONTEND_URL` | *(optional)* | Additional allowed CORS origin for production |
| `AUTHORITY_PASSKEYS` | *(built-in defaults)* | Comma-separated official passkeys accepted for authority elevation |
| `VAPID_CLAIM_EMAIL` | `mailto:support@intelligent-transportation-system.org` | VAPID subject claim for Web Push notifications |
| `DISABLE_RATE_LIMIT` | *(unset)* | Set `true` to bypass IP rate limits during load testing |
