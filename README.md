# 🌊 Marine Plastic Tracker

> An open, validated AI system that turns free Sentinel-2 satellite data into marine-plastic  
> detections and 72-hour drift forecasts — built for ocean agencies (INCOIS / NCCR / Coast Guard).  
> Runs at ₹0 on free tiers; architected for production migration.

---

## Team

| Name | Role |
|------|------|
| Darshan Gadekar | Backend · Infrastructure |
| Krushna Taiwade | Frontend · UI/UX |
| Nalaksh Randhawa | Database · DevOps |
| Nimisha Nair | ML Pipeline · Detection · Drift Forecasting |



---

## Architecture

```
marine-plastic-tracker/
├── frontend/          # React 18 + Vite + TypeScript + TailwindCSS + Leaflet
├── backend/           # Node.js + Express + TypeScript (auth, RBAC, REST, BullMQ)
├── python_engine/     # Python + FastAPI, domain-structured:
│   ├── satellite/     #   Sentinel-2 download, FDI screening, threshold applier
│   ├── ml/            #   11-feature MLP ensemble classifier
│   ├── hotspot/       #   DBSCAN clustering + severity scoring
│   ├── trajectory/    #   RK4 Lagrangian drift + backtrack + uncertainty cone
│   └── api/           #   FastAPI endpoints
├── infra/postgres/    # PostGIS init SQL
├── data/              # Seed imagery + demo scenes (gitignored for large files)
├── models/            # ML model weights (gitignored — download separately)
├── docker-compose.yml # Local dev: Postgres+PostGIS + Redis + all services
└── .env.example       # Environment variable template
```

**One database rule:** PostgreSQL + PostGIS only.  
**Decoupled compute:** Node → Python via BullMQ (Redis-backed). No blocking HTTP calls.  
**External scheduler:** Pipeline triggered via a documented endpoint (GitHub Actions cron).

---

## Quick Start (Docker)

```bash
# 1. Clone and enter
git clone https://github.com/DarshanXY/Marine-Tracker.git
cd Marine-Tracker

# 2. Copy env template
cp .env.example .env
# Edit .env — add your Sentinel Hub credentials (never commit the real .env)

# 3. Spin up everything
docker-compose up --build

# Services:
#   Frontend   →  http://localhost:5173
#   Backend    →  http://localhost:3001
#   API health →  http://localhost:3001/health
#   Python API →  http://localhost:8000
#   API docs   →  http://localhost:8000/docs
#   PgAdmin    →  connect to localhost:5432  db=marine_plastic
```

---

## Quick Start (Local without Docker)

### Prerequisites
- Node.js ≥ 20, npm ≥ 10
- Python ≥ 3.11, pip
- PostgreSQL 15 with PostGIS extension
- Redis 7+

### Backend
```bash
cd backend
npm install
cp ../.env.example ../.env        # edit DATABASE_URL and REDIS_URL
npx prisma migrate dev
npm run dev                       # http://localhost:3001
```

### Python Engine
```bash
cd python_engine
python -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn api.app:app --reload --port 8000
```

### Frontend
```bash
cd frontend
npm install
npm run dev                       # http://localhost:5173
```

---

## ML Pipeline — Detection

The classifier is a **3-seed ensemble of MLPs** (architecture: 11→256→128→64→32→4), trained on **1,081,615 pixels** from MARIDA + MADOS, with focal loss and effective-number class weighting to handle the extreme water/plastic imbalance (~1,134:1).

**11 input features per pixel:**

| Feature | Bands | Separates |
|---------|-------|-----------|
| B04, B06, B08, B8A, B11 | raw bands | downloaded input |
| FDI | B08, B06, B11 | floating matter |
| NDVI | B08, B04 | living algae |
| PI | B08, B04 | plastic NIR/red ratio |
| MNDWI | B08, B11 | water vs matter |
| NDVI-RE | B8A, B06 | Sargassum |
| BRIGHT | mean of 5 bands | foam, glint |

**Pipeline steps:**
1. Sentinel-2 download via Sentinel Hub (or synthetic fallback)
2. FDI screening — keeps pixels where FDI > 0.02, max 500 candidates per scan
3. Synthetic pixel filter — drops synthetic fill-in pixels when real tile data is available (reduces false positives)
4. 11-feature computation with mirrored contract function
5. MLP ensemble classification → confidence threshold 0.648 → HIGH / LOW / Water
6. DBSCAN clustering (eps=0.09°, min_samples=3) → hotspot severity scoring

**Model metrics (MARIDA held-out test set):**

| Metric | Value |
|--------|-------|
| Train accuracy | 98.99% |
| Macro-F1 | **0.818** |
| Plastic precision | 0.776 |
| Plastic F1 | 0.799 |
| False plastic rate (new seas) | 0.7% |

Full per-class confusion matrix in `python_engine/models/metrics.json`.

---

## ML Pipeline — Drift Forecasting

72-hour Lagrangian drift forecast using **RK4 integration** over an ensemble of windage coefficients (1.5%–3%) to produce an **uncertainty cone** (not a single line).

```
dx/dt = u(x,t) + α·W(x,t)
```

where `u` = ocean current, `W` = wind field, `α` = windage coefficient.

**Features:**
- **Forward forecast** — where debris will travel over 72 hours
- **Backtrack** — per-detection source attribution (where did this plastic come from)
- **`forecast_multi()`** — runs independent backtrack for each detection point in a scan
- **Coast clamping** — path halts at coast meridian (a beached parcel does not drift inland)
- **Landfall probability** + coast ETA computed on raw members before clamping
- **Uncertainty cone** — ensemble spread visualised as a polygon on the map

Data source: Open-Meteo marine + wind API (falls back to synthetic sinusoidal when unavailable).

---

## Hotspot Severity

| Tier | Condition |
|------|-----------|
| HIGH | ≥ 10 plastic pixels in cluster |
| MEDIUM | ≥ 5 pixels |
| LOW | ≥ 3 pixels |

Hotspots verified with frozen Clay foundation model patch classifier (dual-model confirmation).

---

## Tech Stack

| Layer | Tech |
|-------|------|
| Frontend | React 18 · Vite 5 · TypeScript 5 · TailwindCSS 3 · Leaflet · Recharts · Framer Motion |
| Backend | Node.js 20 · Express · TypeScript · Prisma ORM · BullMQ · JWT + TOTP |
| Compute | Python 3.11 · FastAPI · rasterio · scikit-learn · numpy · ONNX Runtime |
| Database | PostgreSQL 15 + PostGIS 3.3 |
| Queue | Redis 7 + BullMQ |
| Imagery | Copernicus / Sentinel Hub (free tier) |
| CI | GitHub Actions |

---

## RBAC (7 roles — MVP ships 3)

| Role | Access |
|------|--------|
| Admin | Full system |
| Ministry | All regions, reports |
| CoastGuard | Assigned regions, ops |
| Field | Assigned regions, upload |
| Researcher | All regions (read), model metrics |
| NGO | Assigned regions (limited) |
| Public | Aggregated stats only |

MVP ships CoastGuard + Researcher + Public. Others behind a feature flag.

---

## Free-Tier Deployment (₹0)

| Service | Provider |
|---------|----------|
| Database | Neon.tech (PostgreSQL + PostGIS) |
| Redis | Upstash free tier |
| Backend | Vercel (Services) / Render / Railway |
| Python engine | Vercel (Services) / Render / Railway |
| Frontend | Vercel |
| Scheduler | GitHub Actions cron |
| Imagery | Copernicus Open Access Hub |

### One Vercel project (frontend + API + engine) with Neon

The root `vercel.json` runs three Vercel Services in one project, all on the same domain:

| Path | Service | Root |
|------|---------|------|
| `/api/*`, `/health` | `api` (Express, Prisma) | `backend/` |
| `/engine/*` | `engine` (FastAPI, ONNX classifier) | `python_engine/` via `vercel_app.py` |
| everything else | `web` (Vite SPA) | `frontend/` |

The API reaches the engine through a private service binding (`PYTHON_ENGINE_URL` is set
automatically), and the frontend calls the API on its own origin, so no CORS setup is needed.

1. Import the repo into Vercel with Root Directory left empty; the framework is detected
   as **Services**.
2. Add Neon from the Vercel Marketplace (Storage → Neon) and connect it to the project.
   This sets `DATABASE_URL` and `DATABASE_URL_UNPOOLED`.
3. Set project env vars: `DEMO_MODE=false`, `TRUST_PROXY=1`, `EMBED_DRAIN=0`,
   `SATELLITE_PROVIDER=aws-stac`, `JWT_SECRET`, `JWT_REFRESH_SECRET` (long random strings).
   Do not set `VITE_API_URL`. `aws-stac` scans real Sentinel-2 L2A pixels from AWS Open Data
   (Element84 Earth Search) with no account or key; `cdse` uses Copernicus Sentinel Hub keys instead.
4. Create the tables and the demo data once, from `backend/`, with the Neon URL in `DATABASE_URL`:
   `npx prisma db push`, then `npx tsx prisma/seed.ts`. The seed inserts rows, so run it only once.
5. Deploy. Check `/health` (`"mode":"db"`) and `/engine/health` (`"model_loaded":true`).

The live WebSocket feed is not available on Vercel, so the UI falls back to polling.

### Alternative: demo deploy on Render (no database)

1. **Backend + engine → Render:** New → Blueprint → this repo. `render.yaml` creates
   `marine-tracker-api` (Node, `DEMO_MODE` dataset, generated JWT secrets) and
   `marine-tracker-engine` (FastAPI, ONNX classifier on CPU, live Open-Meteo drift forcing).
   Set `CORS_ORIGIN` in `render.yaml` to your frontend URL.
2. **Frontend → Vercel:** import this repo with Root Directory `frontend` and set
   `VITE_API_URL` to the API URL (e.g. `https://marine-tracker-api.onrender.com`).
   `frontend/vercel.json` keeps deep links working on refresh.
3. Demo logins: `admin` / `cg_officer` / `field_analyst`, password `Demo@1234!`.

Free Render instances sleep after 15 min idle; the first request wakes them (~1 min) and the
UI shows its bundled data meanwhile. Scenes are synthetic until the engine gets a real
satellite source: `SATELLITE_PROVIDER=aws-stac` (no key), or `cdse` with
`SENTINEL_HUB_CLIENT_ID` and `SENTINEL_HUB_CLIENT_SECRET`.

---

## Security

- Never commit `.env` — it is in `.gitignore`
- Sentinel Hub client secret must stay out of git history
- See `.env.example` for all required environment variables

---



