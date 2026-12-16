# ITS — Intelligent Transportation Systems

**Community-powered road incident reporting and real-time traffic awareness.**

ITS helps road users share what is happening around them, validate reports with
local knowledge, and get timely information to make safer travel decisions. It
also gives traffic and emergency operations teams a view of incident activity,
hotspots, and safety trends.

## What ITS offers

| Capability | How it helps |
| --- | --- |
| **Live incident map** | Explore active reports by location, category, severity, and confidence; open an incident for its details and status. |
| **Evidence-based reporting** | Submit a road issue with its location, severity, description, and photo or video evidence. Nearby reports of the same type are surfaced to help reduce duplicates. |
| **Community verification** | Confirm or dispute incidents. Community input and other report signals contribute to an incident confidence score. |
| **Nearby emergency radar** | Bring nearby emergency reports to a signed-in user's attention so they can quickly review and verify what is happening. |
| **Real-time alerts** | Receive in-app updates and browser notifications for new or resolved incidents. Web Push can extend alerts to supported browsers and devices. |
| **Safety analytics** | Review incident heatmaps, hotspots, corridors, and trends; export corridor analysis as CSV. |
| **Authority operations** | Provide a dedicated operations portal for authority users to review incidents and coordinate response. |
| **Personal workspace** | Manage reports, profile, settings, and favorite locations from one account. |

## How it works

1. **Report:** A road user submits an incident with a location and supporting
   media.
2. **Assess:** The service records the report and evaluates available evidence.
   Configure `GEMINI_API_KEY` to enable AI-assisted media assessment.
3. **Corroborate:** Other users can confirm or dispute the incident; confidence
   is updated using report and verification signals.
4. **Respond:** Users see updates in the app, while authority users can review
   the incident through the operations experience.
5. **Learn:** Analytics surface patterns in hotspots, corridors, and incident
   trends.

## Screens and routes

| Route | Experience |
| --- | --- |
| `/` | Product landing page |
| `/login`, `/register` | Account access |
| `/authority` | Authority operations portal |
| `/app/dashboard` | Dashboard and live incident map |
| `/app/live-map` | Live map |
| `/app/report` | Incident reporting |
| `/app/incidents/:id` | Incident details and verification |
| `/app/nearby` | Nearby incidents |
| `/app/reports` | Your submitted reports |
| `/app/analytics` | Hotspots and safety trends |
| `/app/notifications` | Notifications |
| `/app/favorites` | Favorite locations |
| `/app/profile`, `/app/settings` | Profile and preferences |

Routes under `/app` require a signed-in session. The API also provides
authentication, incident, user, verification, location-search, and notification
endpoints. Open `/docs` on a running backend for the full interactive API
reference.

## Built with

- **Frontend:** React 19, React Router, Vite 8, Leaflet / React Leaflet
- **API:** FastAPI and Uvicorn
- **Data:** MongoDB via Motor (async MongoDB driver)
- **Browser capabilities:** WebSocket/SSE live updates, service worker, Web Push

The UI and API are organized as a single project. Vite proxies `/api` requests
and WebSocket connections to the local FastAPI service during development.
MongoDB is recommended for persistent data; if it is unavailable, the backend
uses an in-memory mock database that is reset when the service restarts.

## Run locally

### Requirements

- Node.js 20.19+ or 22.12+
- Python 3.12
- MongoDB for data that should persist between backend restarts

Run the following from the project directory (the directory containing
`package.json`).

1. Install frontend packages:

   ```bash
   npm install
   ```

2. Create a Python environment and install backend packages:

   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\Activate.ps1
   python -m pip install -r backend\requirements.txt
   ```

   On macOS or Linux, create the environment with
   `python3.12 -m venv .venv`, activate it with
   `source .venv/bin/activate`, then install the same requirements file.

3. Optionally create `backend/.env` from the example. This is only needed when
   changing the defaults:

   ```powershell
   Copy-Item backend\.env.example backend\.env
   ```

4. Start the API and frontend in separate terminals:

   ```powershell
   # Terminal 1
   uvicorn backend.main:app --reload --port 8000

   # Terminal 2
   npm run dev
   ```

   The frontend is at <http://127.0.0.1:5173>, the API is at
   <http://127.0.0.1:8000>, and interactive API docs are at
   <http://127.0.0.1:8000/docs>. The backend seeds initial data on startup.
   Alternatively, `npm run backend` starts the API with Uvicorn reload.

## Configuration

Backend settings are read from `backend/.env`. See
[`backend/.env.example`](backend/.env.example).

| Variable | Default | Purpose |
| --- | --- | --- |
| `MONGO_URI` | `mongodb://localhost:27017` | MongoDB connection string |
| `MONGO_DB` | `its_db` | MongoDB database name |
| `FRONTEND_URL` | `http://localhost:5173` | Additional allowed frontend origin for CORS |
| `GEMINI_API_KEY` | — | Optional key for AI-assisted incident media assessment |
| `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY` | Generated if omitted | Web Push keys; set both in production to keep subscriptions valid across restarts |
| `VAPID_CLAIM_EMAIL` | ITS support address | Contact included with Web Push requests |

The frontend optionally accepts `VITE_API_URL` as the API origin, without an
`/api` suffix. In development, it uses the Vite proxy. The included Vercel
configuration rewrites `/api` requests to the deployed Render API.

Use a persistent MongoDB service in production. Keep database credentials and
API keys in the hosting provider's environment settings; the in-memory
fallback is for development only.

## Development commands

| Command | Description |
| --- | --- |
| `npm run dev` | Start the Vite development server |
| `npm run backend` | Start the FastAPI backend with reload |
| `npm run build` | Build the frontend into `dist/` |
| `npm run preview` | Preview the production frontend build |
| `npm run lint` | Run Oxlint |

## Deployment

### Frontend on Vercel

Set the project root to this directory (the one containing `package.json`):

- Install command: `npm install`
- Build command: `npm run build`
- Output directory: `dist`

[`vercel.json`](vercel.json) rewrites API calls to the configured Render API
and routes frontend paths to `index.html`. For a different backend, update the
API rewrite target or set `VITE_API_URL`.

### Backend

Deploy the FastAPI service from this directory with:

```bash
uvicorn backend.main:app --host 0.0.0.0 --port $PORT
```

Set `MONGO_URI`, `MONGO_DB`, and `FRONTEND_URL` in the hosting environment.
`FRONTEND_URL` should be the deployed frontend origin. Configure the optional
AI and Web Push variables if those capabilities are required.

## Project structure

```text
backend/
  main.py                 FastAPI app, lifecycle, CORS, and realtime endpoints
  database.py             MongoDB connection configuration
  routers/                Auth, incidents, users, location, verification, notifications
  services/               Incident confidence and Web Push services
src/
  App.jsx                 Frontend route table
  api/                    API client and feature API modules
  components/             Shared UI and feature components
  context/                Auth, location, and realtime state
  pages/                  Route-level screens
  services/               Browser storage and push notification helpers
  data/mockData.js        Frontend sample data and display constants
public/sw.js              Service worker for browser notifications
```
