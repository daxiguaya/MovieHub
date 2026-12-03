# MovieHub

MovieHub is a private, self-hosted movie and TV discovery application. Its core workflow is:

**Browse chart snapshots → open a title's details → search the configured Xiaoya page.**

It maintains a small local catalogue and favorites, supports TMDB-backed online discovery, and keeps selected chart histories. It is not a media server, downloader, player, or media-library manager.

## Project status

- **Repository:** [daxiguaya/MovieHub](https://github.com/daxiguaya/MovieHub)
- **Default branch:** `main`
- **Runtime:** Docker Compose; intended for a single private operator.
- **Database schema:** v5 in the current application code. Production schema v5 and the catalogue snapshot documented in [Project status](docs/PROJECT-STATUS.md) were last confirmed on 2026-11-26; those counts are historical audit results, not live values.
- **Current chart scope:** Douban Top 250, the imported 2025 annual charts, and separate private IMDb-ranked horror/thriller theme charts. Chart membership depends on the imported snapshots and is not inferred from chart definitions.
- **Ratings:** local catalogue movie-rating presentation uses IMDb ratings where available. Douban-origin rating fields and historical chart source ratings remain separate; TMDB ratings are not substituted into IMDb fields.
- **Maintenance posture:** the first release is deployed. Prefer correctness, source compliance, data safety, and reproducible maintenance over adding infrastructure or unrelated features.

The production data snapshot and known verification boundaries are maintained in [docs/PROJECT-STATUS.md](docs/PROJECT-STATUS.md). Historical implementation notes are in [docs/DEVELOPMENT-PROGRESS.md](docs/DEVELOPMENT-PROGRESS.md).

## Features

- Browse chart definitions, date-stamped snapshots, pagination, snapshot history, and rank changes.
- Search the local catalogue by title/original title and filter by media type, year, rating, genres, and regions.
- View movie and TV details, available metadata, posters, and source identifiers.
- Discover titles through TMDB search and discover endpoints.
- Browse private monthly IMDb-ranked horror and thriller charts. These charts are stored separately from the local movie catalogue.
- Manage local-catalogue and online-discovery favorites in one experience. The backend keeps their storage mechanisms separate and links records only when identity matching is sufficiently strong.
- Open a configured Xiaoya search page for a title. MovieHub does not download or play media.
- Cache provider responses and poster images with bounded retention and size limits.

Availability depends on imported data, provider availability, and configured credentials. A chart definition alone does not mean that a source has been collected or that a snapshot exists.

## Architecture

| Layer | Implementation |
|---|---|
| Frontend | React 18, TypeScript, Vite |
| Frontend server | Unprivileged Nginx serving the static build on container port 8080 |
| API | Python 3.11 container, FastAPI, SQLAlchemy |
| Main database | MovieHub-owned SQLite database, explicit initialization and numbered migrations |
| Provider cache and external favorites | Separate SQLite cache database |
| IMDb ratings | Official IMDb non-commercial dataset, local catalogue fields plus a separate full ratings index |
| IMDb theme charts | Separate SQLite database for reviewed monthly chart snapshots and cached details |
| Metadata/discovery | TMDB API; field-level provenance for imported metadata |
| Reverse proxy | Existing Nginx Proxy Manager (NPM) |
| Runtime | Docker Compose |

Compose defines three services:

- `moviehub`: FastAPI backend, internal container port 8000.
- `moviehub-web`: static frontend and same-origin API reverse proxy, internal container port 8080.
- `moviehub-imdb-updater`: isolated scheduled updater for IMDb ratings and theme-chart maintenance. It has no published port.

The application containers do not publish host ports. In the Synology deployment, NPM forwards `/moviehub/` to `moviehub-web:8080`; the frontend Nginx proxies `/moviehub/api/` to `moviehub:8000`. The frontend build uses `MOVIEHUB_BASE_PATH` (default `/moviehub/`) for routes, assets, API requests, and poster URLs.

The backend, frontend, and updater run as non-root users with read-only root filesystems, dropped Linux capabilities, `no-new-privileges`, and bounded memory/PID settings. Writable application data is mounted separately.

## Data-source and licensing boundaries

- **Douban:** collectors must respect the source's published access rules and robots.txt. The real-time popular and high-rated collection endpoints were retired after access restrictions were confirmed. Do not reintroduce them or attempt to bypass restrictions.
- **TMDB:** used for online discovery, identity resolution, artwork, and selected metadata enrichment. Keep the required attribution and TMDB notice in the product. Review the [TMDB FAQ and terms](https://developer.themoviedb.org/docs/faq) before changing usage.
- **IMDb:** the official ratings dataset and derived index are for personal, non-commercial use. Keep the source dataset, derived data, database, and UI private to the individual user. Do not publish, redistribute, or expose IMDb-derived data through a public service. Review [IMDb datasets](https://www.imdb.com/interfaces/) and [IMDb usage conditions](https://help.imdb.com/article/imdb/general-information/can-i-use-imdb-data-in-my-software/G5JTRESSHJBBHTGX) before future use.
- **Metadata provenance:** missing or ambiguous source values remain missing. Do not infer or fabricate ratings, vote counts, identities, credits, or synopsis text.
- **Synopsis persistence:** the TMDB response cache deliberately strips `overview`; synopsis content is held only in bounded process memory or in the explicitly maintained theme-chart detail store. Do not broaden persistent synopsis collection without reviewing the source and retention policy.

## Development quick start

### Backend

Python 3.10 or newer is required for local development (the container image currently uses Python 3.11). From the repository root:

```sh
cd backend
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt pytest
python -m pytest -q
```

To run the API locally, use a dedicated development data directory and initialize a **new local development database** explicitly:

```sh
export MOVIEHUB_DATA_DIR="$PWD/.data"
export MOVIEHUB_BACKUP_DIR="$PWD/.backups"
mkdir -p "$MOVIEHUB_DATA_DIR" "$MOVIEHUB_BACKUP_DIR"
python -m scripts.init_db
python -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

The initializer refuses to overwrite an existing non-empty database. Never point development commands at the production NAS database.

### Frontend

In a separate terminal:

```sh
cd frontend
npm install
npm test
MOVIEHUB_BASE_PATH=/moviehub/ npm run build
```

Browser E2E tests use Playwright Chromium:

```sh
npx playwright install chromium
npm run test:e2e
```

The frontend build runs TypeScript type-checking before Vite builds the static files. The repository currently does not include a frontend lockfile, so `npm install` is not a fully lockfile-reproducible dependency install.

## Production deployment

Production deployment is not a one-command quick start. For an existing NAS instance:

1. Read [Deployment](docs/DEPLOYMENT.md), [Configuration](docs/CONFIGURATION.md), and [Backup/restore](docs/BACKUP-RESTORE.md).
2. Confirm the active database path and schema version. The API does not create or migrate the database at startup.
3. Run the read-only preflight: `python3 deploy/preflight.py`.
4. Review the exact changes and local Compose overrides before any rollout.
5. Ensure a verified backup exists, then use the reviewed rollout procedure when a database migration or coordinated service update is actually required.
6. Verify `/api/health`, `/api/ready`, the UI under `/moviehub/`, and the expected proxy boundaries.

Do not initialize a production database over an existing database. Do not point MovieHub's database path at a Douban Scout database. A frontend-only change should normally rebuild/recreate only `moviehub-web`; it does not require a backend migration or an NPM container restart. The coordinated rollout script may gracefully reload NPM workers to refresh upstream DNS after container recreation; this is a reload, not a container restart, and should not be run for a README-only or frontend-only change.

### IMDb updater configuration — read before enabling

The updater's runtime configuration is mounted from `MOVIEHUB_IMDB_CONFIG_DIR` (default `./config`) as `/config/imdb-update.json`. The NAS example points this to `/volume1/docker/moviehub/config`. The runtime file is outside the Git checkout so ordinary pulls do not replace it.

The checked-in deployment template `deploy/imdb-update.json.example` currently enables daily IMDb dataset checks and automatic application after quality gates. It also enables monthly horror/thriller candidate generation. The daemon's default for `theme_charts_auto_publish` is **true** even when that key is omitted, so the current template results in quality-gated automatic publication as well. The separate tracked `deploy/imdb-update.json` also has `enabled=true` and `auto_apply=true`.

**Important safety caveats in the current code:**

- If `/config/imdb-update.json` is missing, the daemon currently falls back to built-in defaults with `enabled=true` and `auto_apply=true`. Compose does not itself prevent the updater container from starting without the file. Keep a valid runtime config file mounted and verify it before starting the updater.
- `sh deploy/rollout_online_discovery.sh --deploy` backs up the mounted runtime config, then installs the tracked `deploy/imdb-update.json.example` over it. This deliberately resets runtime updater settings to the repository template, including automatic rating writes and monthly theme-chart auto-publication. Review this behavior and the config diff before running the rollout; do not assume your local settings are preserved.
- The active NAS-mounted config cannot be inferred from the Git repository. Verify `/volume1/docker/moviehub/config/imdb-update.json` on the NAS before relying on the schedule or publication mode.

The updater validates the downloaded official snapshot and applies minimum-match/row-count quality gates before writes. Local IMDb rating fields and the full local ratings index are updated from the official dataset; theme-chart candidates are generated separately and published according to the explicit auto-publish setting. See [IMDb ratings](docs/IMDB-RATINGS.md) and [IMDb theme charts](docs/IMDb-THEME-CHARTS.md).

## Security and data-safety model

- Keep `.env`, API keys, TMDB credentials, runtime updater configuration, databases, backups, and IMDb-derived data out of Git.
- Protected favorites and import operations require `MOVIEHUB_API_KEY`. For NPM deployments, inject the key server-side on the intended protected route; never bake it into the Vite bundle or expose it on general frontend routes.
- The favorites interface may retain an operator-entered API key in that browser's localStorage. Do not use that convenience on a shared or untrusted browser.
- Cross-origin requests are disabled by default. Same-origin reverse-proxy routing does not require a broad CORS allowlist.
- Configure FastAPI's trusted forwarded-header peers to the immediate frontend proxy IP/CIDR. Never trust `*` or a default route.
- Poster retrieval uses an explicit host allowlist, validates DNS destinations and redirects, and checks response type, file signature, and size before caching.
- Scout imports are read-only and validate path/symlink boundaries.
- Use the documented SQLite online-backup/restore utility. Do not copy a live SQLite main database file without its WAL state or a consistent backup.

## Documentation index

- [Project status and production audit snapshot](docs/PROJECT-STATUS.md)
- [Product scope](docs/PRODUCT-SCOPE.md)
- [Development progress history](docs/DEVELOPMENT-PROGRESS.md)
- [Database design](docs/phase4-database-design.md)
- [Deployment and NPM topology](docs/DEPLOYMENT.md)
- [Configuration and database lifecycle](docs/CONFIGURATION.md)
- [Database backup and restore](docs/BACKUP-RESTORE.md)
- [Chart import and validation](docs/CHART-IMPORT.md)
- [Chart source policy](docs/CHART-SOURCES.md)
- [2025 annual chart collector](docs/ANNUAL-CHART-COLLECTOR.md)
- [2025 annual chart artifact review](docs/ANNUAL-2025-ARTIFACT-REVIEW.md)
- [Scout import runbook](docs/SCOUT-IMPORT.md)
- [Scout chart coverage audit](docs/SCOUT-CHART-COVERAGE.md)
- [IMDb ratings workflow and restrictions](docs/IMDB-RATINGS.md)
- [IMDb horror/thriller theme charts](docs/IMDb-THEME-CHARTS.md)
- [TMDB synopsis source research](docs/OVERVIEW-SOURCE-RESEARCH.md)
- [TMDB overview enrichment](docs/TMDB-OVERVIEWS.md)
- [TMDB API compliance](docs/TMDB-API-COMPLIANCE.md)
