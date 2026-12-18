# ITS — Intelligent Transportation Systems


https://github.com/user-attachments/assets/f68ab398-65fd-424d-9549-3bc5a9224ea5


**Real-time, community-verified road incident intelligence, route-aware hazard alerts, and municipal dispatch coordination.**

ITS combines citizen reporting, two-stage AI + proximity verification, live spatial updates, and an official operations portal into a resilient Progressive Web App backed by FastAPI and MongoDB.

![ITS Landing Page and Live Network Telemetry](docs/screenshots/landing-telemetry.jpg)
*Live telemetry ticker and dynamic system counters computed directly from active database records.*

---

## Core Capabilities

| Feature | Description |
| --- | --- |
| **Live Map & Dynamic Telemetry** | Interactive Leaflet incident map with category/severity filters, smart camera follow that pauses during manual panning, and live KPI stats (`/app/dashboard`, `/app/live-map`). |
| **Evidence-Based Reporting & Privacy** | Duplicate detection within `100m` (automatic corroboration), category-tuned auto-expiry, and automatic EXIF/GPS metadata stripping + `<=1280px` image normalization on client and backend (`/app/report`). |
| **Route-Aware Polyline Alerts** | Monitors saved commute polylines within a `450m` corridor to surface dashboard alerts, live map hazard badges, and real-time corridor notifications (`/app/favorites`). |
| **Two-Stage Verification & Audit Trail** | Stage-1 media authenticity screening (Gemini Vision with Pillow/heuristic fallback, `>=70%` threshold) unlocks `1,000m` geofenced crowd voting, community consensus resolution (`>=3` votes), and a timestamped incident audit log (`/app/incidents/:id`). |
| **City-Agnostic Corridor Analytics** | Dynamic `<=1.5 km` spatial hotspot clustering, danger scoring, municipal action recommendations, heatmaps, and CSV exports generated directly from geo-tagged incidents (`/app/analytics`). |
| **Authority Command Portal** | Role-verified operations dashboard with 5-minute inactivity lock verified via server-side passkey API (`/api/auth/unlock-console`), dispatch status transitions, and EXIF-stripped clearance proof photos (`/authority`). |
| **Offline PWA & Web Push** | Service worker app-shell/OSM tile caching (`public/sw.js`), IndexedDB offline report queue with automatic reconnect sync, WebSocket/SSE live feeds, and VAPID push alerts with lockscreen actions. |

---

## Platform Walkthrough

### 1. Live Incident Map & Monitored Corridors
Filter active hazards by category and severity, track monitored commute routes in the sidebar, inspect active incident cards, and view real-time KPI telemetry (`/app/dashboard`, `/app/live-map`).

![Live Incident Map and Dashboard Telemetry](docs/screenshots/live-map-dashboard.jpg)

### 2. Incident Reporting, Real-Time Alerts & Proximity Verification
Submitted reports run client/server EXIF stripping and Stage-1 evidence screening before broadcasting via WebSocket/SSE to trigger live alert toasts and `< 1,000m` emergency confirmation prompts (`/app/report`).

![Incident Reporting with Live Broadcast Toast and Emergency Verification](docs/screenshots/reporting-realtime-verification.jpg)

### 3. Municipal Authority Command & Dispatch Console
Authenticated traffic officials access a dedicated dispatch console featuring a server-enforced 5-minute inactivity lock, incident severity/consensus triage, crew assignment, and audit-logged resolution workflows (`/authority`).

![Authority Operations Command Portal](docs/screenshots/authority-portal.jpg)

---

## Tech Stack & Architecture

- **Frontend:** React 19, React Router 7, Vite 8, Leaflet (`react-leaflet`, `leaflet.heat`), Lucide React, Oxlint.
- **Backend:** FastAPI, Uvicorn, Motor (async MongoDB driver with `mongomock-motor` fallback for offline local dev), Pydantic v2, HTTPX, Pillow, Passlib/bcrypt, Python-JOSE (JWT), PyWebPush.
- **Performance & Reliability:** Batched `$in` MongoDB queries (no N+1 per-incident verification lookups), startup collection indexes, non-blocking `httpx.AsyncClient` and `run_in_threadpool` offloading, and IP sliding-window rate limiting (`429` + `Retry-After`).
- **Security Model:** Strict bcrypt password verification (`DEMO_MODE=false` by default), role-based authority checks backed by `db.authorities` / `db.users`, server-enforced identity (`payload.user_id` ignored on verification), and environment-managed `JWT_SECRET` & `AUTHORITY_PASSKEYS`.

---

## Quick Start

### Prerequisites
- **Node.js** `22+` (or `20.19+`)
- **Python** `3.12`
- **MongoDB** (Atlas or local instance for persistence; falls back automatically to in-memory `mongomock-motor` in development)

### Setup & Run

```powershell
# 1. Install frontend dependencies
npm install

# 2. Create Python environment and install backend packages
py -3.12 -m venv .venv
.venv\Scripts\Activate.ps1        # macOS/Linux: source .venv/bin/activate
python -m pip install -r backend\requirements.txt

# 3. Configure backend environment variables
Copy-Item backend\.env.example backend\.env
# Edit backend/.env to set a strong JWT_SECRET and comma-separated AUTHORITY_PASSKEYS
```

Start the API and frontend in separate terminals from the repository root:

```powershell
# Terminal 1 — FastAPI backend (http://127.0.0.1:8000, Swagger docs at /docs)
uvicorn backend.main:app --reload --port 8000

# Terminal 2 — Vite dev server (http://127.0.0.1:5173, proxies /api/* and WS to :8000)
npm run dev
```

---

## Configuration

See [`.env.example`](.env.example) and [`backend/.env.example`](backend/.env.example) for full templates.

| Variable | Default | Purpose |
| --- | --- | --- |
| `MONGO_URI` | `mongodb://localhost:27017` | MongoDB connection string |
| `MONGO_DB` | `its_db` | Target MongoDB database name |
| `JWT_SECRET` | Ephemeral in dev; **required in prod** | Signing key for JWT session tokens |
| `AUTHORITY_PASSKEYS` | — | Comma-separated server passkeys for Authority Portal elevation & console unlock |
| `DEMO_MODE` | `false` | Enables ephemeral guest citizen demo logins when `true` |
| `FRONTEND_URL` | `http://localhost:5173` | Additional allowed CORS origin |
| `GEMINI_API_KEY` | — | Optional Gemini Vision API key for media screening |
| `VAPID_PUBLIC_KEY` / `PRIVATE_KEY` | Auto-generated in dev | Web Push keys (set statically in production) |
| `VITE_API_URL` | *(uses Vite/Vercel proxy)* | Optional explicit backend origin (without `/api`) |

---

## Commands, Tests & CI

| Command | Purpose |
| --- | --- |
| `npm run dev` | Start Vite frontend dev server (`127.0.0.1:5173`) |
| `npm run backend` | Start FastAPI backend with reload (`127.0.0.1:8000`) |
| `npm run lint` | Run Oxlint across `src/` |
| `npm run build` | Build production frontend bundle to `dist/` |
| `pytest tests/ -v` | Run all backend & Node-backed integration tests |

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) automatically runs `npm run lint`, `npm run build`, and `pytest tests/ -v` on pushes and pull requests to `main`.

---

## Deployment

- **Frontend (Vercel):** Uses [`vercel.json`](vercel.json) to rewrite `/api/*` requests to the deployed Render API and serve SPA routes cleanly (`npm run build` → `dist/`).
- **Backend (Render / ASGI):** Deploy from repository root with `uvicorn backend.main:app --host 0.0.0.0 --port $PORT` and set `MONGO_URI`, `MONGO_DB`, `JWT_SECRET`, `AUTHORITY_PASSKEYS`, and `FRONTEND_URL`.

For full backend endpoint documentation, see [`BACKEND.md`](BACKEND.md).

---

## Project Structure

```text
.github/workflows/ci.yml   CI workflow (Oxlint, Vite build, Pytest)
docs/screenshots/          Product UI screenshots
backend/
  main.py                  FastAPI app, lifespan seeding/indexes, CORS, WebSocket route
  auth.py                  Bcrypt hashing, JWT validation, authority guards
  database.py              Motor client, batch `$in` helpers, startup indexes
  schemas.py               Pydantic request/response models & serializer helpers
  routers/                 Auth, incidents, location, notifications, users, verifications
  services/                Confidence/EXIF sanitizer, Web Push dispatcher, rate limiter
public/sw.js               Service worker (app shell/tile caching, sync & Web Push)
src/
  App.jsx                  Route definitions & lazy-loaded code splits
  api/                     HTTP client and domain API wrappers
  components/              Map, analytics, reporting, verification, profile & layout UI
  context/                 Auth, location & realtime providers + dedicated hooks
  pages/                   Landing, auth, authority portal & protected app pages
  services/                IndexedDB offline queue, favorites & polyline alerts, push helpers
  utils/                   Client-side EXIF stripping & image/video media helpers
tests/                     Backend API, security, performance & Node unit test suite
```
