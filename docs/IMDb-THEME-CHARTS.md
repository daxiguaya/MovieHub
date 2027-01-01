# IMDb Horror and Thriller Theme Charts

## Scope

MovieHub exposes two private, read-only themed charts:

- `horror-high`: Horror (TMDB genre ID 27)
- `thriller-high`: Thriller (TMDB genre ID 53)

The two charts may share titles. They are independent of the Douban chart-import pipeline and do not create or modify rows in the `movies` catalogue.

## Eligibility rules

A title must satisfy all of the following:

- IMDb `titleType == movie`
- IMDb Horror chart: rating at least 6.0
- IMDb Thriller chart: rating at least 6.5
- Both charts: IMDb vote count at least 25,000
- The corresponding TMDB genre ID is present
- Documentary is excluded if either IMDb genres include Documentary or TMDB genre ID 99 is present

IMDb `isAdult=true` is retained and exposed as an adult-content marker. IMDb and TMDB titles are both retained; title spelling or translation differences do not invalidate an otherwise verified mapping.

IMDb is the sole rating and ranking source. TMDB supplies the linked movie identity and metadata only. Ordering is IMDb rating descending, IMDb vote count descending, then title ascending.

## Snapshot and refresh policy

- Membership is fixed by a monthly candidate snapshot.
- IMDb rating and vote-count values are read from the existing local, read-only `imdb-ratings.sqlite3` index when a chart is requested. The order therefore follows the latest installed IMDb ratings index without rebuilding the membership snapshot.
- A monthly candidate pair is generated automatically by the existing isolated IMDb updater on the configured day, after that day's IMDb ratings/index refresh succeeds.
- Candidate generation writes private candidate artifacts and a per-title JSONL audit. With automatic publication enabled, the updater validates the artifacts and quality gates, then imports both charts atomically; a failed gate leaves the existing live snapshots unchanged.
- The private per-title JSONL audit and source files remain archival inputs; runtime chart requests do not rescan IMDb TSV files or repeat IMDb-to-TMDB matching.

## Storage

The private CSV/JSONL archive is expected at:

```text
/data/discovery/theme-charts/YYYY-MM-DD/
```

The first runtime request imports the initial reviewed snapshot from:

```text
/data/discovery/theme-charts/2026-12-02/horror.csv
/data/discovery/theme-charts/2026-12-02/thriller.csv
```

The imported membership is stored in a separate SQLite database beside the application database:

```text
/data/db/theme-charts.sqlite3
```

This database is independent of `movies.db`, `imdb-ratings.sqlite3`, and the bounded TMDB response cache. The full audit JSONL remains in the archive and is not loaded into the runtime database.

## Monthly candidate generation and automatic publication

The existing `moviehub-imdb-updater` container also runs the monthly candidate builder; no additional service or container is introduced. Its schedule is controlled by the same mounted `config/imdb-update.json` file:

For an existing NAS configuration, preserve the daily settings and add these monthly keys if desired. Automatic publication is opt-in and is explicitly set to `true` in this example:

```json
{
  "theme_charts_enabled": true,
  "theme_charts_run_day": 1,
  "theme_charts_run_at": "02:00",
  "theme_charts_refresh_basics": true,
  "theme_charts_auto_publish": true
}
```


- Daily IMDb ratings/index refresh: `run_at` (default 00:00 Asia/Shanghai).
- Monthly candidate generation: `theme_charts_run_day` and `theme_charts_run_at` (default day 1 at 02:00 Asia/Shanghai).
- The monthly job runs only after the current day's IMDb refresh has succeeded.
- `theme_charts_max_pages` and `theme_charts_min_tmdb_votes` are retained as deprecated compatibility settings; the IMDb-first builder does not use them to limit candidate coverage.
- `theme_charts_refresh_basics` defaults to `true`: each monthly run downloads a fresh official `title.basics.tsv.gz` before candidate generation.
- `theme_charts_auto_publish` defaults to `false`: candidate artifacts remain private for manual review unless automatic publication is explicitly enabled in the mounted runtime config. The checked-in example explicitly sets it to `true`; do not assume that template value is active on the NAS.
- The Basics download is written to a temporary `.part` file, checked for the required TSV columns and full gzip/CRC integrity, and atomically replaces the previous cache only after validation. A failed download leaves the previous cache intact and the monthly run fails/retries rather than silently using stale metadata.

For Horror (TMDB genre 27) and Thriller (genre 53), IMDb defines the candidate universe: the builder first reads every row in the private local IMDb ratings index meeting the lowest chart threshold (rating >= 6.0 and votes >= 25,000), then scans the freshly downloaded official `title.basics.tsv.gz` for those IMDb IDs. After genre classification, Horror candidates must meet rating >= 6.0 and Thriller candidates must meet rating >= 6.5. Both retain the shared 25,000-vote minimum. Only `titleType == movie` entries are retained, and IMDb Documentary titles are excluded. IMDb Horror/Thriller genre tags are not required, because IMDb and TMDB genre taxonomies differ.

Each remaining IMDb ID is resolved with TMDB `/find/{imdb_id}?external_source=imdb_id`. A mapping is accepted only when TMDB returns exactly one movie result; zero or multiple results are excluded. TMDB genre IDs classify the final charts, and TMDB Documentary (genre 99) is excluded. One title may appear in both charts. IMDb `isAdult=true` titles remain eligible and are marked in the CSV. Ordering is IMDb rating descending, vote count descending, then IMDb title ascending. No title fuzzy matching or TMDB Discover prefilter is used.

The private mapping cache lives beside the Basics cache at `/data/discovery/theme-chart-candidates/.source-cache/imdb-tmdb-mappings-v2.json`. It stores only IMDb-ID-to-TMDB-ID mappings plus genre IDs, titles, and release dates needed for chart classification/display; it does not persist overview text, ratings, or source TSV data. Entries are reused for up to 45 days; expired or malformed entries are re-resolved by exact IMDb ID. IDs that no longer meet the IMDb ratings threshold are removed from the cache. Duplicate TMDB IDs mapped from multiple IMDb IDs are excluded together. The cache is private runtime data and must never be committed to GitHub.

The private output is written under:

```text
/data/discovery/theme-chart-candidates/YYYY-MM-DD/
  horror.csv
  thriller.csv
  audit.jsonl
  review-report.json
  DIFF.md
```

The official IMDb basics file is cached outside the dated output directories under `/data/discovery/theme-chart-candidates/.source-cache/title.basics.tsv.gz`. It is refreshed on each scheduled monthly candidate run by default; set `theme_charts_refresh_basics` to `false` only if you deliberately want to reuse the last verified copy. Candidate files and IMDb-derived material must remain private and must never be committed to GitHub.

Candidate generation also writes `audit.jsonl`, with exactly one record for every IMDb ratings-qualified ID and an explicit decision such as missing Basics, non-movie, documentary, unmatched/ambiguous mapping, conflicting mapping, non-target genre, or inclusion in one/both charts. The report includes audit record and decision counts plus SHA-256 checksums for both CSVs and the JSONL audit.

With `theme_charts_auto_publish: true`, the updater runs a fail-closed publication gate after generation. It verifies artifact hashes, audit completeness and uniqueness, report consistency, IMDb thresholds, movie type, documentary exclusion, TMDB genre membership, duplicate IDs, cross-chart overlap, chart sizes (20–2,000 each), count changes (no more than 50% versus the prior snapshot), missing Basics ratio (at most 1%), unmatched/ambiguous mapping ratio (at most 5%), and conflicting mapping ratio (at most 1%). A failed gate records a blocked result and keeps the previous live charts. A passing pair is imported in one SQLite transaction; the previous dated snapshots remain in the database.

The updater stores the result in its state file as `last_theme_candidate_result.automatic_publish` and logs whether the pair was published or blocked. Candidate CSVs and audit data remain private and must never be committed to GitHub. The existing dated chart snapshots remain in the theme-chart SQLite database, so the prior snapshot is retained when a newer month is published.

When `theme_charts_auto_publish` is omitted or set to `false`, use the manual approval flow. In that mode, inspect both CSVs, the report and `DIFF.md`, set `approved` to `true`, then run the explicit importer:

```sh
cd /volume1/docker/moviehub
docker compose run --rm --no-deps moviehub python -m scripts.import_theme_charts \
  --snapshot-dir /data/discovery/theme-chart-candidates/YYYY-MM-DD \
  --snapshot-date YYYY-MM-DD \
  --approved
```

The manual importer verifies the approval flag, snapshot date, and both CSV checksums before validating the required columns, IMDb IDs, movie type, chart-specific rating thresholds (Horror >= 6.0; Thriller >= 6.5), the shared 25,000-vote minimum, and genre membership. Both charts are imported atomically; a failure leaves the previous live snapshots intact. This manual path is only needed when automatic publication is disabled.

## API

`GET /api/theme-charts/horror-high?page=1&page_size=24`

`GET /api/theme-charts/thriller-high?page=1&year=2020`

The response includes the monthly membership date, rank, TMDB identity, IMDb ID, current IMDb rating/vote count, and adult-content flag. Poster/backdrop paths are lazily filled from TMDB for the visible page and stored in the existing bounded provider cache; this does not request or persist synopsis text. The existing `/api/discovery/movie/{tmdb_id}` detail endpoint and external-favorites API remain the detail and save paths.

## Privacy and source restrictions

IMDb-derived snapshots and ratings are private, non-commercial personal-use data. Do not commit the audit JSONL, CSVs, SQLite database, or derived membership data to the public repository. Keep the existing IMDb dataset terms and TMDB attribution requirements.


## Daily IMDb→TMDB mapping cache maintenance

The monthly candidate build still enforces the 45-day hard TTL: an expired or invalid
mapping must be resolved again through the exact IMDb ID `/find` lookup, and a failed
lookup fails the candidate build rather than silently accepting stale data.

To avoid a large expiry wave every other month, the existing IMDb updater daemon also
refreshes a bounded batch of the oldest cached mappings once per day. It reuses the
same private `.source-cache/imdb-tmdb-mappings-v2.json` file and the existing ratings
index; it does not add a container, scan/download IMDb Basics daily, discover new
eligible IDs, approve candidates, or modify live chart snapshots. The monthly Basics
refresh remains responsible for discovering the current eligible title set.
The daily cache-maintenance pass requires `theme_charts_enabled: true` and an
existing local IMDb ratings index; it can run even when the separate daily IMDb
dataset updater setting `enabled` is false. Monthly candidate generation remains
gated on a successful IMDb updater run for that local date, so automatic monthly
generation also requires `enabled: true`.

Defaults are `theme_charts_mapping_refresh_at: "03:00"` and
`theme_charts_mapping_refresh_batch_size: 100` in the configured timezone. The
daily batch runs after the successful daily IMDb index check and skips the day on
which the monthly candidate build has just refreshed the cache. It removes mappings
whose IMDb IDs no longer meet the rating/vote thresholds, refreshes oldest entries
first, and checkpoints completed lookups every 25 requests. A later API failure
preserves completed work and is retried by the daemon. Monthly generation remains
the final completeness gate: any still-expired mapping must be refreshed then, or
the review generation fails closed.

At the current roughly 3,000-title candidate scale, 100 lookups per day rotates the
cache in about 30 days, leaving margin inside the 45-day hard TTL. If the eligible
mapping set grows materially beyond 4,000 entries, increase the daily batch size
before relying on the same refresh interval.


## Published-database comparison baseline and manual quality-gated publication

Since the January 2027 updater change, the authoritative comparison baseline for monthly candidate generation is the latest published Horror/Thriller snapshot pair in `/data/db/theme-charts.sqlite3`. The updater reads both membership sets in read-only mode and requires:

- Both charts have a latest snapshot.
- Both latest snapshots have the same `snapshot_date`.
- Each snapshot's declared `member_count` matches the number of distinct stored IMDb IDs and is non-zero.

If any check fails, candidate generation stops. It must not fall back to `last_theme_published_date`, a prior candidate directory, or the initial CSV archive. The candidate report records the database baseline date and counts. This is important after a manual publication, because updater state and archived candidate CSVs may lag behind the live database.

### Manual publication when automatic publication is disabled

Candidate generation itself never publishes. When `theme_charts_auto_publish` is false, generate the dated candidate directory, review both CSVs, `DIFF.md`, `review-report.json`, and the per-title `audit.jsonl`. Then run the same full quality-gated publisher used by the automatic updater:

```sh
cd /volume1/docker/moviehub

docker compose exec -T moviehub-imdb-updater python - <<'PY'
from pathlib import Path
import json
from scripts.publish_theme_charts import publish_candidates

snapshot_dir = Path(
    "/data/discovery/theme-chart-candidates/YYYY-MM-DD"
)
result = publish_candidates(snapshot_dir, "YYYY-MM-DD")
print(json.dumps(result, ensure_ascii=False, indent=2))

if not result.get("published"):
    raise SystemExit("Publication blocked; preserve the artifacts and investigate the quality-gate result.")
PY
```

Replace both date placeholders with the exact candidate date. The publisher verifies the report date, SHA-256 checksums, complete and unique per-title audit, report consistency, IMDb and TMDB eligibility, mapping quality ratios, chart sizes, count-change limits, and chart overlap. It imports both charts atomically and verifies that both latest database snapshots have the requested date and expected counts. A blocked or failed publication must not be bypassed by editing the CSV, audit, or report to force acceptance.

The older `scripts.import_theme_charts --approved` path is a legacy direct-import path: it checks the manual approval flag, CSV checksums, and row-level import validation, but it does **not** run the full `publish_candidates()` audit/quality-gate suite. Do not use that importer as a substitute for the quality-gated monthly publication workflow described above. In particular, do not set `approved=true` merely to make a candidate publishable.

A successful publication changes only the separate theme-chart SQLite snapshots. It does not require rebuilding the API/frontend or restarting NPM unless a separately diagnosed runtime issue requires it.
