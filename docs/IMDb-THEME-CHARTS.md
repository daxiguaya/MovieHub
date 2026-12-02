# IMDb Horror and Thriller Theme Charts

## Scope

MovieHub exposes two private, read-only themed charts:

- `horror-high`: Horror (TMDB genre ID 27)
- `thriller-high`: Thriller (TMDB genre ID 53)

The two charts may share titles. They are independent of the Douban chart-import pipeline and do not create or modify rows in the `movies` catalogue.

## Eligibility rules

A title must satisfy all of the following:

- IMDb `titleType == movie`
- IMDb rating at least 7.0
- IMDb vote count at least 25,000
- The corresponding TMDB genre ID is present
- Documentary is excluded if either IMDb genres include Documentary or TMDB genre ID 99 is present

IMDb `isAdult=true` is retained and exposed as an adult-content marker. IMDb and TMDB titles are both retained; title spelling or translation differences do not invalidate an otherwise verified mapping.

IMDb is the sole rating and ranking source. TMDB supplies the linked movie identity and metadata only. Ordering is IMDb rating descending, IMDb vote count descending, then title ascending.

## Snapshot and refresh policy

- Membership is fixed by a monthly candidate snapshot.
- IMDb rating and vote-count values are read from the existing local, read-only `imdb-ratings.sqlite3` index when a chart is requested. The order therefore follows the latest installed IMDb ratings index without rebuilding the membership snapshot.
- A newer monthly pair of reviewed CSV files can be imported explicitly. No scheduled job is created by this feature.
- The original JSONL audit and source files remain archival inputs; the runtime does not rescan IMDb TSV files or repeat IMDb-to-TMDB matching.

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

## Explicit monthly import

Place a reviewed `horror.csv` and `thriller.csv` pair in a new dated directory under `/data/discovery/theme-charts/`, then run inside the backend container:

```sh
python -m scripts.import_theme_charts \
  --snapshot-dir /data/discovery/theme-charts/2027-01-01 \
  --snapshot-date 2027-01-01
```

The importer validates the required columns, IMDb IDs, movie type, rating/vote thresholds, and genre membership before writing either chart. It imports both charts atomically. It does not download source datasets, perform provider matching, schedule itself, or touch the movie catalogue.

## API

`GET /api/theme-charts/horror-high?page=1&page_size=24`

`GET /api/theme-charts/thriller-high?page=1&year=2020`

The response includes the monthly membership date, rank, TMDB identity, IMDb ID, current IMDb rating/vote count, and adult-content flag. Poster/backdrop paths are lazily filled from TMDB for the visible page and stored in the existing bounded provider cache; this does not request or persist synopsis text. The existing `/api/discovery/movie/{tmdb_id}` detail endpoint and external-favorites API remain the detail and save paths.

## Privacy and source restrictions

IMDb-derived snapshots and ratings are private, non-commercial personal-use data. Do not commit the audit JSONL, CSVs, SQLite database, or derived membership data to the public repository. Keep the existing IMDb dataset terms and TMDB attribution requirements.
